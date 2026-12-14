"""Servidor MCP de Facturación: consultas, borradores (#37) y validación (#38, #86).

Lo lanza el gateway como subproceso stdio (``python -m mcp_servers.invoicing``) y solo expone
las herramientas declaradas en ``config/mcp_servers.yaml``. El riesgo y las aprobaciones los
decide el gateway: este servidor solo valida los datos y habla con Odoo.

Cada respuesta incluye ``odoo_refs`` (por ejemplo ``["crm.lead:46", "account.move:13"]``)
para la auditoría.
"""

from collections.abc import Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from odoo_client import OdooClient, OdooError

# Estado de la factura: nombre en español que ve el agente ↔ valor en Odoo.
STATES = {"borrador": "draft", "publicada": "posted", "cancelada": "cancel"}
STATE_LABELS = {odoo: label for label, odoo in STATES.items()}
State = Literal["borrador", "publicada", "cancelada"]

PAYMENT_LABELS = {
    "not_paid": "no_pagada",
    "in_payment": "en_proceso_de_pago",
    "paid": "pagada",
    "partial": "pagada_parcialmente",
    "reversed": "revertida",
}

INVOICE_FIELDS = [
    "id",
    "name",
    "partner_id",
    "invoice_date",
    "amount_untaxed",
    "amount_total",
    "state",
    "payment_state",
    "invoice_origin",
]
LEAD_FIELDS = ["id", "name", "partner_id", "expected_revenue", "stage_id"]

# IVA de venta (19 %): el mismo impuesto que usan las facturas de la carga ficticia.
VAT_DOMAIN = [["type_tax_use", "=", "sale"], ["amount", "=", 19], ["amount_type", "=", "percent"]]
# Tolerancia al comparar el monto declarado con el de la oportunidad (redondeo de decimales).
AMOUNT_TOLERANCE = 1.0


def create_tools(client: OdooClient) -> list[Callable[..., dict[str, Any]]]:
    """Herramientas de facturación, conectadas a ``client``."""

    def consultar_facturas(
        cliente_id: Annotated[
            int | None,
            Field(ge=1, description="Id del cliente; si se omite, considera todos los clientes."),
        ] = None,
        estado: Annotated[
            State | None, Field(description="Filtra por estado de la factura.")
        ] = None,
        limite: Annotated[
            int, Field(ge=1, le=50, description="Máximo de facturas a devolver.")
        ] = 20,
    ) -> dict[str, Any]:
        """Consulta facturas de venta: número, cliente, fecha, montos, estado y estado de pago.

        Los borradores aún no tienen número. Si la lista está vacía, no hay facturas que
        coincidan; no inventes otras.
        """
        domain: list[Any] = [["move_type", "=", "out_invoice"]]
        if cliente_id is not None:
            domain.append(["partner_id", "=", cliente_id])
        if estado is not None:
            domain.append(["state", "=", STATES[estado]])
        invoices = client.search_read("account.move", domain, INVOICE_FIELDS, limit=limite)
        return {
            "facturas": [_invoice(invoice) for invoice in invoices],
            "odoo_refs": [f"account.move:{invoice['id']}" for invoice in invoices],
        }

    def crear_borrador_desde_oportunidad(
        oportunidad_id: Annotated[
            int, Field(ge=1, description="Id de la oportunidad ganada, de listar_oportunidades.")
        ],
        monto_esperado: Annotated[
            float,
            Field(
                gt=0,
                description=(
                    "Monto esperado de la oportunidad en CLP, tal como lo informó "
                    "listar_oportunidades. Se verifica contra Odoo."
                ),
            ),
        ],
    ) -> dict[str, Any]:
        """Prepara una factura en borrador a partir de una oportunidad ganada.

        La factura queda para el cliente de la oportunidad, con una línea por su monto esperado
        más IVA. Solo crea el borrador: publicarla (validarla) es otra acción y requiere
        aprobación. Si la oportunidad no está ganada o ya tiene factura, no crea nada.
        """
        lead = _won_lead(client, oportunidad_id)
        if abs(lead["expected_revenue"] - monto_esperado) > AMOUNT_TOLERANCE:
            raise ToolError(
                f"El monto indicado ({monto_esperado:,.0f}) no coincide con el de la "
                f"oportunidad ({lead['expected_revenue']:,.0f}). Vuelve a consultarla."
            )
        existing = client.search_read(
            "account.move",
            [
                ["move_type", "=", "out_invoice"],
                ["invoice_origin", "=", _origin(oportunidad_id)],
                ["state", "!=", "cancel"],
            ],
            ["id", "state"],
            limit=1,
        )
        if existing:
            raise ToolError(
                f"La oportunidad {oportunidad_id} ya tiene la factura id {existing[0]['id']} "
                f"({STATE_LABELS.get(existing[0]['state'])}); no se creó otra."
            )

        invoice_id = client.create(
            "account.move",
            {
                "move_type": "out_invoice",
                "partner_id": lead["partner_id"][0],
                "invoice_origin": _origin(oportunidad_id),
                "invoice_line_ids": [
                    [
                        0,
                        0,
                        {
                            "name": f"Servicio según oportunidad {lead['name']}",
                            "quantity": 1,
                            "price_unit": lead["expected_revenue"],
                            "tax_ids": [[6, 0, [vat_id()]]],
                        },
                    ]
                ],
            },
        )
        [invoice] = client.read("account.move", [invoice_id], INVOICE_FIELDS)
        return {
            "factura_id": invoice_id,
            "cliente": invoice["partner_id"][1],
            "monto_neto": invoice["amount_untaxed"],
            "monto_total": invoice["amount_total"],
            "estado": STATE_LABELS.get(invoice["state"], invoice["state"]),
            "odoo_refs": [
                f"crm.lead:{oportunidad_id}",
                f"res.partner:{lead['partner_id'][0]}",
                f"account.move:{invoice_id}",
            ],
        }

    def validar_factura(
        factura_id: Annotated[
            int, Field(ge=1, description="Id de la factura en borrador, de consultar_facturas.")
        ],
        monto_total: Annotated[
            float,
            Field(
                gt=0,
                description=(
                    "Monto total de la factura en CLP (con IVA), tal como lo informó "
                    "consultar_facturas. Se verifica contra Odoo al validar."
                ),
            ),
        ],
    ) -> dict[str, Any]:
        """Valida (publica) una factura en borrador: Odoo le asigna número y queda emitida.

        Es una acción de riesgo alto: requiere justificación y la aprobación de un supervisor
        antes de ejecutarse. Solo valida facturas en borrador y cuyo total sigue siendo el
        indicado: si la factura cambió desde que se pidió la validación, no la publica.
        """
        found = client.search_read(
            "account.move",
            [["id", "=", factura_id], ["move_type", "=", "out_invoice"]],
            ["id", "state", "amount_total"],
            limit=1,
        )
        if not found:
            raise ToolError(f"No existe una factura de venta con id {factura_id}.")
        if found[0]["state"] != "draft":
            state = STATE_LABELS.get(found[0]["state"], found[0]["state"])
            raise ToolError(
                f"La factura {factura_id} no está en borrador (estado: {state}); "
                "solo se validan borradores. No se cambió nada."
            )
        # Revalidación al ejecutar (amenaza GW-03): el supervisor aprobó este monto; si la
        # factura cambió mientras esperaba la aprobación, no se publica.
        if abs(found[0]["amount_total"] - monto_total) > AMOUNT_TOLERANCE:
            raise ToolError(
                f"El monto indicado ({monto_total:,.0f}) no coincide con el total actual de la "
                f"factura {factura_id} ({found[0]['amount_total']:,.0f}): la factura cambió "
                "o el monto es incorrecto. No se publicó; vuelve a consultarla y pide una "
                "nueva validación."
            )
        try:
            client.call("account.move", "action_post", ids=[factura_id])
        except OdooError as exc:
            raise ToolError(f"Odoo no pudo validar la factura {factura_id}: {exc}") from exc
        [invoice] = client.read("account.move", [factura_id], INVOICE_FIELDS)
        return {
            **_invoice(invoice),
            "odoo_refs": [
                f"account.move:{factura_id}",
                f"res.partner:{invoice['partner_id'][0]}",
            ],
        }

    vat_cache: list[int] = []

    def vat_id() -> int:
        """Id del IVA de venta en Odoo; se consulta una vez y queda en memoria."""
        if not vat_cache:
            taxes = client.search_read("account.tax", VAT_DOMAIN, ["id"], limit=1)
            if not taxes:
                raise ToolError("Odoo no tiene configurado el IVA de venta del 19 %.")
            vat_cache.append(taxes[0]["id"])
        return vat_cache[0]

    return [consultar_facturas, crear_borrador_desde_oportunidad, validar_factura]


def _won_lead(client: OdooClient, lead_id: int) -> dict[str, Any]:
    """Oportunidad ganada y con cliente; si no, un ``ToolError`` que explica por qué."""
    found = client.search_read(
        "crm.lead",
        [["id", "=", lead_id], ["type", "=", "opportunity"]],
        LEAD_FIELDS,
        limit=1,
    )
    if not found:
        raise ToolError(f"No existe una oportunidad con id {lead_id}.")
    lead = found[0]
    won = client.search_read(
        "crm.lead", [["id", "=", lead_id], ["stage_id.is_won", "=", True]], ["id"], limit=1
    )
    if not won:
        stage = lead["stage_id"][1] if lead.get("stage_id") else "sin etapa"
        raise ToolError(
            f"La oportunidad {lead_id} no está ganada (etapa: {stage}); solo se facturan "
            "oportunidades ganadas. No se creó ninguna factura."
        )
    if not lead.get("partner_id"):
        raise ToolError(f"La oportunidad {lead_id} no tiene cliente asociado.")
    return lead


def _origin(lead_id: int) -> str:
    """Origen que se guarda en la factura para encontrarla desde la oportunidad."""
    return f"crm.lead:{lead_id}"


def _invoice(invoice: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": invoice["id"],
        "numero": invoice.get("name") or None,  # los borradores no tienen número
        "cliente_id": invoice["partner_id"][0] if invoice.get("partner_id") else None,
        "cliente": invoice["partner_id"][1] if invoice.get("partner_id") else None,
        "fecha": invoice.get("invoice_date") or None,
        "monto_neto": invoice.get("amount_untaxed"),
        "monto_total": invoice.get("amount_total"),
        "estado": STATE_LABELS.get(invoice["state"], invoice["state"]),
        "estado_pago": PAYMENT_LABELS.get(
            invoice.get("payment_state"), invoice.get("payment_state")
        ),
    }
