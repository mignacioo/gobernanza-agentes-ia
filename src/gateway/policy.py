"""Motor de políticas: qué herramientas puede usar cada agente y con qué riesgo.

Las políticas se declaran en ``config/policies.yaml`` y se validan con pydantic al iniciar.

- **Denegación por defecto** (RS-POL-01): un agente o una herramienta que no aparece en la
  política queda denegado. ``default`` solo admite ``deny``.
- **Riesgo** ``bajo`` < ``medio`` < ``alto``. ``escalate_if`` lo sube según los argumentos
  (nunca lo baja). El riesgo alto exigirá aprobación humana (#40).
- **Justificación:** con ``require_justification: true``, una invocación sin justificación se
  bloquea.
- **Condiciones de bloqueo:** ``deny_if`` bloquea la invocación si un argumento cumple la
  condición (misma sintaxis que ``escalate_if``, sin ``to``).
- **Plantillas:** ``extends`` fusiona, en orden, plantillas de ``config/policies/`` con el
  mismo formato; el archivo local las ajusta. Una herramienta con valor ``null`` en el
  archivo local quita la que venía de la plantilla.

Uso::

    engine = load_policies("config/policies.yaml", known_tools={"crm.buscar_clientes", ...})
    decision = engine.evaluate("agente-comercial", "crm.buscar_clientes", {"texto": "Rojas"})
    decision.allowed, decision.risk, decision.reason
"""

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from common.config import ConfigError, format_validation_errors

logger = logging.getLogger(__name__)

DEFAULT_POLICIES_PATH = Path("config/policies.yaml")
# Carpeta de las plantillas, relativa al archivo de políticas: config/policies/base/...
TEMPLATES_DIR_NAME = "policies"

# Identificadores: agente "agente-comercial", herramienta "crm.buscar_clientes".
AgentId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*$", max_length=64)]
ToolName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$", max_length=129)]


class Risk(StrEnum):
    BAJO = "bajo"
    MEDIO = "medio"
    ALTO = "alto"

    @property
    def level(self) -> int:
        return list(Risk).index(self)


def _as_list(value: Any) -> Any:
    """Permite escribir ``escalate_if`` o ``deny_if`` como una regla o como lista de reglas."""
    return [value] if isinstance(value, dict) else value


class Condition(BaseModel):
    """Comparación sobre el argumento ``field``: exactamente una de gt, gte, lt, lte o eq."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: Annotated[str, Field(min_length=1)]
    gt: float | None = None
    gte: float | None = None
    lt: float | None = None
    lte: float | None = None
    eq: float | str | bool | None = None

    @model_validator(mode="after")
    def exactly_one_comparison(self) -> Self:
        given = [op for op in ("gt", "gte", "lt", "lte", "eq") if getattr(self, op) is not None]
        if len(given) != 1:
            raise ValueError("indica exactamente una comparación: gt, gte, lt, lte o eq")
        return self

    def matches(self, arguments: Mapping[str, Any]) -> bool:
        """``True`` si la regla aplica. Si el campo no viene, no aplica.

        Si viene con un tipo que no se puede comparar (por ejemplo, texto en vez de número),
        se considera que **aplica**: ante la duda se sube el riesgo o se bloquea.
        """
        if self.field not in arguments:
            return False
        value = arguments[self.field]
        if self.eq is not None:
            return value == self.eq
        if isinstance(value, bool) or not isinstance(value, int | float):
            return True
        if self.gt is not None:
            return value > self.gt
        if self.gte is not None:
            return value >= self.gte
        if self.lt is not None:
            return value < self.lt
        return self.lte is not None and value <= self.lte


class EscalateIf(Condition):
    """Sube el riesgo a ``to`` si el argumento ``field`` cumple la comparación."""

    to: Risk


class DenyIf(Condition):
    """Bloquea la invocación si el argumento ``field`` cumple la comparación."""


class ToolPolicy(BaseModel):
    """Política de una herramienta para un agente."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    risk: Risk
    require_justification: bool = False
    escalate_if: Annotated[list[EscalateIf], BeforeValidator(_as_list)] = Field(
        default_factory=list
    )
    deny_if: Annotated[list[DenyIf], BeforeValidator(_as_list)] = Field(default_factory=list)


class AgentPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # None ("null" en YAML) quita una herramienta heredada de una plantilla.
    tools: dict[ToolName, ToolPolicy | None] = Field(default_factory=dict)


class PolicyFile(BaseModel):
    """Contenido de ``policies.yaml`` o de una plantilla."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    default: Literal["deny"] = "deny"
    extends: list[str] = Field(default_factory=list)
    agents: dict[AgentId, AgentPolicy] = Field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    risk: Risk
    reason: str
    # True si se bloqueó solo porque faltó la justificación (el gateway se lo indica al agente).
    missing_justification: bool = False


class PolicyEngine:
    """Evalúa invocaciones contra la política ya fusionada con sus plantillas."""

    def __init__(self, agents: Mapping[str, Mapping[str, ToolPolicy]]) -> None:
        self._agents = {agent: dict(tools) for agent, tools in agents.items()}

    def allowed_tools(self, agent_id: str) -> set[str]:
        """Herramientas que el agente puede ver; vacío si el agente no tiene política."""
        return set(self._agents.get(agent_id, {}))

    def evaluate(
        self,
        agent_id: str,
        tool: str,
        args: Mapping[str, Any] | None = None,
        *,
        justification: str | None = None,
    ) -> Decision:
        """Decide si la invocación se permite y con qué riesgo."""
        tools = self._agents.get(agent_id)
        if tools is None:
            return Decision(False, Risk.ALTO, f"el agente {agent_id} no tiene política")
        policy = tools.get(tool)
        if policy is None:
            return Decision(False, Risk.ALTO, f"{tool} no está permitida para {agent_id}")

        for rule in policy.deny_if:
            if rule.matches(args or {}):
                return Decision(False, policy.risk, f"{tool}: {rule.field} bloqueado por deny_if")

        risk, reasons = policy.risk, [f"riesgo {policy.risk} por política"]
        for rule in policy.escalate_if:
            if rule.matches(args or {}) and rule.to.level > risk.level:
                risk = rule.to
                reasons.append(f"sube a {rule.to} por {rule.field}")

        if policy.require_justification and not (justification or "").strip():
            return Decision(False, risk, f"{tool} exige una justificación", True)
        return Decision(True, risk, "; ".join(reasons))


def load_policies(
    path: str | Path = DEFAULT_POLICIES_PATH, known_tools: Iterable[str] | None = None
) -> PolicyEngine:
    """Lee, valida y fusiona las políticas; ``ConfigError`` con un mensaje legible si fallan.

    Si se indica ``known_tools`` (las herramientas de ``mcp_servers.yaml``), las herramientas
    de la política que no existen allí generan una advertencia en el log.
    """
    path = Path(path)
    local = _read_policy_file(path)
    templates_dir = (path.parent / TEMPLATES_DIR_NAME).resolve()

    merged: dict[str, dict[str, ToolPolicy | None]] = {}
    for template_name in local.extends:
        template_path = (templates_dir / template_name).resolve()
        if not template_path.is_relative_to(templates_dir):
            raise ConfigError(f"{path}: extends: {template_name} está fuera de {templates_dir}")
        template = _read_policy_file(template_path)
        if template.extends:
            raise ConfigError(f"{template_path}: una plantilla no puede usar extends")
        _merge(merged, template)
    _merge(merged, local)

    agents = {
        agent: {tool: policy for tool, policy in tools.items() if policy is not None}
        for agent, tools in merged.items()
    }
    if known_tools is not None:
        _warn_unknown_tools(agents, set(known_tools))
    return PolicyEngine(agents)


def _read_policy_file(path: Path) -> PolicyFile:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"{path}: no existe el archivo") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: no es un YAML válido ({exc})") from exc
    try:
        return PolicyFile.model_validate(raw if raw is not None else {})
    except ValidationError as exc:
        raise ConfigError(format_validation_errors(path, exc)) from exc


def _merge(merged: dict[str, dict[str, ToolPolicy | None]], policy: PolicyFile) -> None:
    """Agrega las herramientas de ``policy``; las posteriores reemplazan a las anteriores."""
    for agent, agent_policy in policy.agents.items():
        merged.setdefault(agent, {}).update(agent_policy.tools)


def _warn_unknown_tools(agents: Mapping[str, Mapping[str, ToolPolicy]], known: set[str]) -> None:
    for agent, tools in agents.items():
        for tool in sorted(set(tools) - known):
            logger.warning("política de %s: %s no existe en mcp_servers.yaml", agent, tool)
