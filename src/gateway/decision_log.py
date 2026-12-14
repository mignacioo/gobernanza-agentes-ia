"""Registro estructurado de las decisiones del gateway (#42), mientras no exista la traza (#47).

Cada decisión (permitida, bloqueada, pendiente, aprobada, rechazada, ejecutada, fallida) se
agrega como una línea JSON en ``logs/gateway_decisions.jsonl`` (git ignora ``logs/``)::

    {"timestamp": "...", "agente": "agente-comercial", "herramienta": "crm.eliminar_oportunidad",
     "resultado": "bloqueada", "riesgo": "alto", "motivo": "... no está permitida para ..."}

No guarda argumentos ni justificaciones, que pueden traer datos personales (RS-AUD-02). La
traza encadenada de #47 reemplazará este archivo como registro de auditoría.
"""

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_DECISIONS_LOG = Path("logs/gateway_decisions.jsonl")


class DecisionLog:
    """Agrega decisiones al archivo; crea la carpeta si no existe."""

    def __init__(self, path: Path | str = DEFAULT_DECISIONS_LOG) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(
        self, *, agent_id: str, tool: str, outcome: str, risk: str, reason: str
    ) -> dict[str, str]:
        entry = {
            "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "agente": agent_id,
            "herramienta": tool,
            "resultado": outcome,
            "riesgo": risk,
            "motivo": reason,
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock, self.path.open("a", encoding="utf-8") as file:
            file.write(line)
        return entry

    def read(self) -> list[dict[str, str]]:
        """Todas las decisiones registradas (para pruebas y revisión manual)."""
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]
