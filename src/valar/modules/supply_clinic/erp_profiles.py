"""ERP Header Profiles & Safe Pre-Read Resolution for Wedge #1 Supply Clinic Modules.

Supports profiles ``auto``, ``generic``, ``medisyn``, ``trakcare``, and ``sap`` across
all 9 internal tables. Concrete ERP profiles extend the ``generic`` base alias maps
while keeping canonical keys strictly disjoint and free of PHI/SaMD marker collisions.

SAP MM notes (v0.6.0):
- ``lgort`` maps to ``bodega`` across inventory and PO tables, while ``werks`` maps to
  ``hospital_id`` in ``kardex`` and ``movements`` (and is intentionally NOT mapped to
  ``bodega`` in ``po_pareto`` / ``po_dispersion``) so SAP MM exports containing both
  ``WERKS`` and ``LGORT`` never trigger a column alias collision.
- ``sap`` outflow movement types include ``"201"``, ``"261"``, and ``"601"`` in addition
  to the generic Spanish outflow labels. Valar v0.6.0 expects non-negative movement
  quantities and does NOT perform reversal netting against ``"202"``, ``"262"``, or
  ``"602"``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from valar.core import read_table_headers_safe

SUPPORTED_ERP_PROFILES: tuple[str, ...] = (
    "auto",
    "generic",
    "medisyn",
    "trakcare",
    "sap",
)
_CONCRETE_ERP_PROFILES: tuple[str, ...] = ("generic", "medisyn", "trakcare", "sap")
_AUTO_CANDIDATE_PROFILES: tuple[str, ...] = ("medisyn", "trakcare", "sap")

INTERNAL_TABLE_KINDS: tuple[str, ...] = (
    "po_pareto",
    "po_dispersion",
    "agreed_prices",
    "kardex",
    "movements",
    "consignment_1way",
    "or_usage",
    "account_charges",
    "vendor_invoices",
)
_INTERNAL_TABLE_KIND_SET: frozenset[str] = frozenset(INTERNAL_TABLE_KINDS)
_SUPPORTED_PROFILE_SET: frozenset[str] = frozenset(SUPPORTED_ERP_PROFILES)
_CORPORATE_RUT_TABLE_KINDS: frozenset[str] = frozenset(
    {"po_pareto", "po_dispersion", "agreed_prices"}
)

_PARETO_EXTRA_STRUCTURAL_COLS: tuple[str, ...] = (
    "OrganismoPublico",
    "UnidadCompra",
)

_COL_SEP_RE = re.compile(r"[\s/-]+")

_BASE_OUTFLOW_MOVEMENT_TYPES: frozenset[str] = frozenset(
    {"EGRESO", "CONSUMO", "SALIDA", "DISPENSACION"}
)
_PROFILE_OUTFLOW_MOVEMENT_TYPES: dict[str, frozenset[str]] = {
    "generic": _BASE_OUTFLOW_MOVEMENT_TYPES,
    "medisyn": _BASE_OUTFLOW_MOVEMENT_TYPES | frozenset({"DESPACHO"}),
    "trakcare": _BASE_OUTFLOW_MOVEMENT_TYPES | frozenset({"ISSUE", "DISPENSE", "CONSUMPTION"}),
    "sap": _BASE_OUTFLOW_MOVEMENT_TYPES | frozenset({"201", "261", "601"}),
}

_REQUIRED_COLS_BY_TABLE: dict[str, tuple[str, ...]] = {
    "po_pareto": (),
    "po_dispersion": ("cantidad",),
    "agreed_prices": ("sku", "precio_pactado"),
    "kardex": (
        "hospital_id",
        "bodega",
        "sku",
        "ven_class",
        "lot_id",
        "quantity",
        "days_to_expiry",
    ),
    "movements": (
        "hospital_id",
        "bodega",
        "sku",
        "fecha",
        "tipo_movimiento",
        "cantidad",
    ),
    "consignment_1way": (
        "case_id_anon",
        "sku",
        "qty_used_or",
        "qty_billed_patient_account",
        "qty_invoiced_vendor",
        "invoiced_unit_price_clp",
    ),
    "or_usage": ("case_id_anon", "sku", "qty_used_or"),
    "account_charges": ("case_id_anon", "sku", "qty_billed_patient_account"),
    "vendor_invoices": (
        "case_id_anon",
        "sku",
        "qty_invoiced_vendor",
        "invoiced_unit_price_clp",
    ),
}

_GENERIC_CONSIGNMENT_BASE: dict[str, tuple[str, ...]] = {
    "case_id_anon": (
        "case_id",
        "caso_anon",
        "id_caso",
        "id_caso_anon",
        "episodio_anon",
        "cirugia_id",
    ),
    "pabellon": ("quirofano", "or_room", "sala_pabellon", "pabellon_id"),
    "sku": (
        "sku",
        "codigo_sku",
        "codigo_articulo",
        "codigo_producto",
        "cod_articulo",
        "item_code",
        "codigo",
    ),
    "udi_lot": ("lote_udi", "lote", "lot_id", "udi", "serie_lote"),
    "nombre_proveedor": (
        "NombreProveedor",
        "nombre_proveedor",
        "nombreproveedor",
        "razon_social_proveedor",
    ),
    "proveedor": ("proveedor", "supplier", "vendor", "rut_proveedor"),
    "qty_used_or": (
        "cantidad_usada_pabellon",
        "cant_usada_pabellon",
        "qty_used",
        "uso_pabellon",
        "cantidad_pabellon",
    ),
    "qty_billed_patient_account": (
        "cantidad_cargada_cuenta",
        "cant_cargada_cuenta",
        "qty_billed",
        "qty_billed_account",
        "cantidad_cuenta",
        "cargos_cuenta",
    ),
    "qty_invoiced_vendor": (
        "cantidad_facturada_proveedor",
        "cant_facturada_proveedor",
        "qty_invoiced",
        "cantidad_facturada",
        "cantidad_factura",
    ),
    "contract_unit_price_clp": (
        "precio_contrato",
        "precio_pactado",
        "precio_unitario_contrato",
        "contract_unit_price",
        "contract_price",
    ),
    "invoiced_unit_price_clp": (
        "precio_facturado",
        "precio_unitario_facturado",
        "invoiced_unit_price",
        "precio_factura",
        "unit_price_invoiced",
    ),
    "tipo_moneda": ("TipoMoneda", "tipo_moneda"),
    "moneda": ("moneda", "currency", "divisa"),
}

_GENERIC_ALIAS_MAPS: dict[str, dict[str, tuple[str, ...]]] = {
    "po_pareto": {
        "codigo_onu": ("codigoProductoONU", "codigo_producto_onu", "codigo_onu", "unspsc"),
        "sku": (
            "sku",
            "codigo_sku",
            "codigo_articulo",
            "codigo_producto",
            "cod_articulo",
            "item_code",
        ),
        "segmento_onu": ("segmento_onu", "segmentoONU", "segmento"),
        "rubro_n1": ("RubroN1", "rubro_n1", "categoria", "familia"),
        "rubro_n2": ("RubroN2", "rubro_n2", "subcategoria"),
        "rubro_n3": ("RubroN3", "rubro_n3"),
        "nombre_proveedor": _GENERIC_CONSIGNMENT_BASE["nombre_proveedor"],
        "proveedor": _GENERIC_CONSIGNMENT_BASE["proveedor"],
        "moneda_item": ("monedaItem", "moneda_item"),
        "tipo_moneda": ("TipoMoneda", "tipo_moneda"),
        "moneda": ("moneda", "currency", "divisa"),
        "total_linea_neto": ("totalLineaNeto", "total_linea_neto"),
        "monto_neto": ("monto_neto", "total_neto", "valor_neto", "net_amount"),
        "precio_neto": ("precioNeto", "precio_neto"),
        "precio_unitario": ("precio_unitario", "valor_unitario", "unit_price"),
        "cantidad": ("Cantidad", "cantidad", "qty", "unidades"),
        "orden_compra": ("orden_compra", "oc", "numero_oc", "po_number", "codigo_oc"),
        "bodega": ("bodega", "almacen", "centro_costo", "warehouse"),
        "fecha": ("fecha", "fecha_oc", "fecha_emision", "date"),
    },
    "po_dispersion": {
        "orden_compra": ("orden_compra", "oc", "numero_oc", "po_number", "codigo_oc"),
        "codigo_onu": ("codigoProductoONU", "codigo_producto_onu", "codigo_onu", "unspsc"),
        "sku": (
            "sku",
            "codigo_sku",
            "codigo_articulo",
            "codigo_producto",
            "cod_articulo",
            "item_code",
        ),
        "nombre_proveedor": _GENERIC_CONSIGNMENT_BASE["nombre_proveedor"],
        "proveedor": _GENERIC_CONSIGNMENT_BASE["proveedor"],
        "bodega": (
            "bodega",
            "almacen",
            "centro_costo",
            "warehouse",
            "unidad_compra",
            "UnidadCompra",
        ),
        "cantidad": ("Cantidad", "cantidad", "qty", "unidades"),
        "precio_neto": ("precioNeto", "precio_neto"),
        "precio_unitario": ("precio_unitario", "valor_unitario", "unit_price"),
        "total_linea_neto": ("totalLineaNeto", "total_linea_neto"),
        "monto_neto": ("monto_neto", "total_neto", "valor_neto", "net_amount"),
        "moneda_item": ("monedaItem", "moneda_item"),
        "tipo_moneda": ("TipoMoneda", "tipo_moneda"),
        "moneda": ("moneda", "currency", "divisa"),
        "fecha": ("fecha", "fecha_oc", "fecha_emision", "date"),
    },
    "agreed_prices": {
        "sku": _GENERIC_CONSIGNMENT_BASE["sku"],
        "nombre_proveedor": _GENERIC_CONSIGNMENT_BASE["nombre_proveedor"],
        "proveedor": _GENERIC_CONSIGNMENT_BASE["proveedor"],
        "precio_pactado": (
            "precio_pactado",
            "precio_convenio",
            "precio_contrato",
            "contract_unit_price_clp",
            "contract_unit_price",
            "contract_price",
            "agreed_price",
            "precio_unitario_pactado",
        ),
        "tipo_moneda": ("TipoMoneda", "tipo_moneda"),
        "moneda": ("moneda", "currency", "divisa"),
    },
    "kardex": {
        "hospital_id": (
            "hospital",
            "clinica",
            "clinica_id",
            "sede",
            "establecimiento",
            "centro",
            "site_id",
        ),
        "bodega": (
            "almacen",
            "farmacia",
            "warehouse",
            "unidad",
            "deposito",
            "subbodega",
        ),
        "sku": (
            "codigo_sku",
            "codigo",
            "cod_sku",
            "codigo_producto",
            "producto",
            "articulo",
            "item_code",
            "codigo_articulo",
        ),
        "ven_class": (
            "ven",
            "clasificacion_ven",
            "clase_ven",
            "criticidad",
            "categoria_ven",
        ),
        "lot_id": (
            "lote",
            "lot",
            "numero_lote",
            "nro_lote",
            "cod_lote",
            "batch",
            "batch_id",
        ),
        "quantity": (
            "cantidad",
            "stock",
            "saldo",
            "existencia",
            "qty",
            "unidades",
            "stock_actual",
        ),
        "daily_demand": (
            "demanda_diaria",
            "consumo_diario",
            "consumo_promedio_diario",
            "cdd",
            "avg_daily_demand",
            "uso_diario",
        ),
        "days_to_expiry": (
            "dias_vencimiento",
            "dias_para_vencer",
            "dias_a_vencer",
            "dte",
            "dias_caducidad",
            "dias_expiracion",
        ),
        "unit_cost_clp": (
            "costo_unitario",
            "costo_unitario_clp",
            "precio_unitario",
            "precio_unitario_clp",
            "valor_unitario",
            "unit_cost",
            "costo_promedio",
        ),
    },
    "movements": {
        "hospital_id": (
            "hospital",
            "clinica",
            "clinica_id",
            "sede",
            "establecimiento",
            "centro",
            "site_id",
        ),
        "bodega": (
            "almacen",
            "farmacia",
            "warehouse",
            "unidad",
            "deposito",
            "subbodega",
        ),
        "sku": (
            "codigo_sku",
            "codigo",
            "cod_sku",
            "codigo_producto",
            "producto",
            "articulo",
            "item_code",
            "codigo_articulo",
        ),
        "fecha": (
            "date",
            "fecha_movimiento",
            "fecha_registro",
            "movement_date",
            "timestamp",
        ),
        "tipo_movimiento": (
            "tipo",
            "movimiento",
            "movement_type",
            "tipo_mov",
            "operacion",
            "clase_movimiento",
        ),
        "cantidad": ("quantity", "qty", "unidades", "cant"),
    },
    "consignment_1way": dict(_GENERIC_CONSIGNMENT_BASE),
    "or_usage": {
        "case_id_anon": _GENERIC_CONSIGNMENT_BASE["case_id_anon"],
        "pabellon": _GENERIC_CONSIGNMENT_BASE["pabellon"],
        "sku": _GENERIC_CONSIGNMENT_BASE["sku"],
        "udi_lot": _GENERIC_CONSIGNMENT_BASE["udi_lot"],
        "nombre_proveedor": _GENERIC_CONSIGNMENT_BASE["nombre_proveedor"],
        "proveedor": _GENERIC_CONSIGNMENT_BASE["proveedor"],
        "qty_used_or": _GENERIC_CONSIGNMENT_BASE["qty_used_or"],
        "contract_unit_price_clp": _GENERIC_CONSIGNMENT_BASE["contract_unit_price_clp"],
        "tipo_moneda": _GENERIC_CONSIGNMENT_BASE["tipo_moneda"],
        "moneda": _GENERIC_CONSIGNMENT_BASE["moneda"],
    },
    "account_charges": {
        "case_id_anon": _GENERIC_CONSIGNMENT_BASE["case_id_anon"],
        "pabellon": _GENERIC_CONSIGNMENT_BASE["pabellon"],
        "sku": _GENERIC_CONSIGNMENT_BASE["sku"],
        "qty_billed_patient_account": _GENERIC_CONSIGNMENT_BASE["qty_billed_patient_account"],
    },
    "vendor_invoices": {
        "invoice_id": (
            "factura_id",
            "numero_factura",
            "nro_factura",
            "folio_factura",
            "folio",
            "doc_factura",
        ),
        "invoice_date": ("fecha_factura", "fecha_emision", "fecha_documento", "fecha"),
        "case_id_anon": _GENERIC_CONSIGNMENT_BASE["case_id_anon"],
        "pabellon": _GENERIC_CONSIGNMENT_BASE["pabellon"],
        "sku": _GENERIC_CONSIGNMENT_BASE["sku"],
        "udi_lot": _GENERIC_CONSIGNMENT_BASE["udi_lot"],
        "nombre_proveedor": _GENERIC_CONSIGNMENT_BASE["nombre_proveedor"],
        "proveedor": _GENERIC_CONSIGNMENT_BASE["proveedor"],
        "qty_invoiced_vendor": _GENERIC_CONSIGNMENT_BASE["qty_invoiced_vendor"],
        "invoiced_unit_price_clp": _GENERIC_CONSIGNMENT_BASE["invoiced_unit_price_clp"],
        "contract_unit_price_clp": _GENERIC_CONSIGNMENT_BASE["contract_unit_price_clp"],
        "tipo_moneda": _GENERIC_CONSIGNMENT_BASE["tipo_moneda"],
        "moneda": _GENERIC_CONSIGNMENT_BASE["moneda"],
    },
}

_MEDISYN_PO_EXT: dict[str, tuple[str, ...]] = {
    "sku": ("cod_prestacion_insumo", "cod_insumo_medisyn"),
    "bodega": ("bodega_medisyn", "cod_bodega_medisyn"),
    "orden_compra": ("folio_oc_medisyn", "nro_oc_medisyn"),
    "proveedor": ("rut_prestador_juridico", "cod_proveedor_medisyn"),
    "nombre_proveedor": ("razon_social_medisyn",),
    "monto_neto": ("monto_neto_medisyn",),
    "precio_unitario": ("precio_unitario_medisyn",),
    "cantidad": ("cantidad_medisyn",),
    "moneda": ("moneda_medisyn",),
    "fecha": ("fecha_oc_medisyn",),
}

_TRAKCARE_PO_EXT: dict[str, tuple[str, ...]] = {
    "sku": ("stock_item_code", "inc_item_code"),
    "bodega": ("receiving_location", "ctloc_code"),
    "orden_compra": ("po_number_tc", "inpo_no"),
    "proveedor": ("vendor_tax_id", "apven_code"),
    "nombre_proveedor": ("vendor_name_tc",),
    "monto_neto": ("line_total_tc", "net_amount_tc"),
    "precio_unitario": ("unit_cost_tc", "unit_price_tc"),
    "cantidad": ("order_qty_tc",),
    "moneda": ("currency_code_tc",),
    "fecha": ("po_date_tc",),
}

# AUD-009: SAP PO maps lgort -> bodega and intentionally omits werks from po_*
# so SAP MM exports containing both WERKS and LGORT never trigger alias collisions.
_SAP_PO_EXT: dict[str, tuple[str, ...]] = {
    "sku": ("matnr",),
    "bodega": ("lgort",),
    "orden_compra": ("ebeln",),
    "proveedor": ("lifnr",),
    "nombre_proveedor": ("name1_lifnr",),
    "monto_neto": ("netwr",),
    "precio_unitario": ("netpr",),
    "cantidad": ("menge",),
    "moneda": ("waers",),
    "fecha": ("bedat",),
}

_ERP_EXTENSIONS: dict[str, dict[str, dict[str, tuple[str, ...]]]] = {
    "medisyn": {
        "po_pareto": _MEDISYN_PO_EXT,
        "po_dispersion": _MEDISYN_PO_EXT,
        "agreed_prices": {
            "sku": ("cod_prestacion_insumo", "cod_insumo_medisyn"),
            "proveedor": ("rut_prestador_juridico", "cod_proveedor_medisyn"),
            "nombre_proveedor": ("razon_social_medisyn",),
            "precio_pactado": ("precio_convenio_medisyn", "valor_convenio_medisyn"),
            "moneda": ("moneda_medisyn",),
        },
        "kardex": {
            "hospital_id": ("sucursal_medisyn", "clinica_medisyn"),
            "bodega": ("bodega_medisyn", "cod_bodega_medisyn"),
            "sku": ("cod_prestacion_insumo", "cod_insumo_medisyn"),
            "ven_class": ("clasif_ven_medisyn",),
            "lot_id": ("lote_medisyn", "serie_lote_medisyn"),
            "quantity": ("saldo_medisyn", "stock_medisyn"),
            "daily_demand": ("consumo_diario_medisyn",),
            "days_to_expiry": ("dias_venc_medisyn",),
            "unit_cost_clp": ("costo_promedio_medisyn",),
        },
        "movements": {
            "hospital_id": ("sucursal_medisyn", "clinica_medisyn"),
            "bodega": ("bodega_medisyn", "cod_bodega_medisyn"),
            "sku": ("cod_prestacion_insumo", "cod_insumo_medisyn"),
            "fecha": ("fecha_mov_medisyn",),
            "tipo_movimiento": ("tipo_mov_medisyn",),
            "cantidad": ("cantidad_mov_medisyn",),
        },
        "consignment_1way": {
            "case_id_anon": ("folio_pabellon_anon", "caso_medisyn_anon"),
            "pabellon": ("pabellon_medisyn",),
            "sku": ("cod_prestacion_insumo", "cod_insumo_medisyn"),
            "udi_lot": ("lote_medisyn", "serie_lote_medisyn"),
            "proveedor": ("rut_prestador_juridico", "cod_proveedor_medisyn"),
            "nombre_proveedor": ("razon_social_medisyn",),
            "qty_used_or": ("cant_pabellon_medisyn",),
            "qty_billed_patient_account": ("cant_cuenta_medisyn",),
            "qty_invoiced_vendor": ("cant_facturada_medisyn",),
            "contract_unit_price_clp": ("precio_convenio_medisyn",),
            "invoiced_unit_price_clp": ("precio_factura_medisyn",),
            "moneda": ("moneda_medisyn",),
        },
        "or_usage": {
            "case_id_anon": ("folio_pabellon_anon", "caso_medisyn_anon"),
            "pabellon": ("pabellon_medisyn",),
            "sku": ("cod_prestacion_insumo", "cod_insumo_medisyn"),
            "udi_lot": ("lote_medisyn", "serie_lote_medisyn"),
            "proveedor": ("rut_prestador_juridico", "cod_proveedor_medisyn"),
            "nombre_proveedor": ("razon_social_medisyn",),
            "qty_used_or": ("cant_pabellon_medisyn",),
            "contract_unit_price_clp": ("precio_convenio_medisyn",),
            "moneda": ("moneda_medisyn",),
        },
        "account_charges": {
            "case_id_anon": ("folio_pabellon_anon", "caso_medisyn_anon"),
            "pabellon": ("pabellon_medisyn",),
            "sku": ("cod_prestacion_insumo", "cod_insumo_medisyn"),
            "qty_billed_patient_account": ("cant_cuenta_medisyn",),
        },
        "vendor_invoices": {
            "invoice_id": ("folio_dte_medisyn",),
            "invoice_date": ("fecha_dte_medisyn",),
            "case_id_anon": ("folio_pabellon_anon", "caso_medisyn_anon"),
            "pabellon": ("pabellon_medisyn",),
            "sku": ("cod_prestacion_insumo", "cod_insumo_medisyn"),
            "udi_lot": ("lote_medisyn", "serie_lote_medisyn"),
            "proveedor": ("rut_prestador_juridico", "cod_proveedor_medisyn"),
            "nombre_proveedor": ("razon_social_medisyn",),
            "qty_invoiced_vendor": ("cant_facturada_medisyn",),
            "invoiced_unit_price_clp": ("precio_factura_medisyn",),
            "contract_unit_price_clp": ("precio_convenio_medisyn",),
            "moneda": ("moneda_medisyn",),
        },
    },
    "trakcare": {
        "po_pareto": _TRAKCARE_PO_EXT,
        "po_dispersion": _TRAKCARE_PO_EXT,
        "agreed_prices": {
            "sku": ("stock_item_code", "inc_item_code"),
            "proveedor": ("vendor_tax_id", "apven_code"),
            "nombre_proveedor": ("vendor_name_tc",),
            "precio_pactado": ("contract_rate_tc", "agreed_cost_tc"),
            "moneda": ("currency_code_tc",),
        },
        "kardex": {
            "hospital_id": ("hospital_code_tc", "facility_code_tc"),
            "bodega": ("receiving_location", "ctloc_code"),
            "sku": ("stock_item_code", "inc_item_code"),
            "ven_class": ("ven_category_tc",),
            "lot_id": ("batch_number_tc", "inclb_batch"),
            "quantity": ("stock_on_hand_tc",),
            "daily_demand": ("avg_daily_usage_tc",),
            "days_to_expiry": ("days_to_exp_tc",),
            "unit_cost_clp": ("unit_cost_tc",),
        },
        "movements": {
            "hospital_id": ("hospital_code_tc", "facility_code_tc"),
            "bodega": ("receiving_location", "ctloc_code"),
            "sku": ("stock_item_code", "inc_item_code"),
            "fecha": ("trans_date_tc",),
            "tipo_movimiento": ("trans_type_tc",),
            "cantidad": ("trans_qty_tc",),
        },
        "consignment_1way": {
            "case_id_anon": ("theatre_case_anon", "or_case_tc_anon"),
            "pabellon": ("theatre_room", "or_theatre_tc"),
            "sku": ("stock_item_code", "inc_item_code"),
            "udi_lot": ("batch_number_tc", "inclb_batch"),
            "proveedor": ("vendor_tax_id", "apven_code"),
            "nombre_proveedor": ("vendor_name_tc",),
            "qty_used_or": ("theatre_qty_used_tc",),
            "qty_billed_patient_account": ("account_qty_billed_tc",),
            "qty_invoiced_vendor": ("vendor_qty_invoiced_tc",),
            "contract_unit_price_clp": ("contract_rate_tc",),
            "invoiced_unit_price_clp": ("invoiced_cost_tc",),
            "moneda": ("currency_code_tc",),
        },
        "or_usage": {
            "case_id_anon": ("theatre_case_anon", "or_case_tc_anon"),
            "pabellon": ("theatre_room", "or_theatre_tc"),
            "sku": ("stock_item_code", "inc_item_code"),
            "udi_lot": ("batch_number_tc", "inclb_batch"),
            "proveedor": ("vendor_tax_id", "apven_code"),
            "nombre_proveedor": ("vendor_name_tc",),
            "qty_used_or": ("theatre_qty_used_tc",),
            "contract_unit_price_clp": ("contract_rate_tc",),
            "moneda": ("currency_code_tc",),
        },
        "account_charges": {
            "case_id_anon": ("theatre_case_anon", "or_case_tc_anon"),
            "pabellon": ("theatre_room", "or_theatre_tc"),
            "sku": ("stock_item_code", "inc_item_code"),
            "qty_billed_patient_account": ("account_qty_billed_tc",),
        },
        "vendor_invoices": {
            "invoice_id": ("invoice_no_tc",),
            "invoice_date": ("invoice_date_tc",),
            "case_id_anon": ("theatre_case_anon", "or_case_tc_anon"),
            "pabellon": ("theatre_room", "or_theatre_tc"),
            "sku": ("stock_item_code", "inc_item_code"),
            "udi_lot": ("batch_number_tc", "inclb_batch"),
            "proveedor": ("vendor_tax_id", "apven_code"),
            "nombre_proveedor": ("vendor_name_tc",),
            "qty_invoiced_vendor": ("vendor_qty_invoiced_tc",),
            "invoiced_unit_price_clp": ("invoiced_cost_tc",),
            "contract_unit_price_clp": ("contract_rate_tc",),
            "moneda": ("currency_code_tc",),
        },
    },
    "sap": {
        "po_pareto": _SAP_PO_EXT,
        "po_dispersion": _SAP_PO_EXT,
        "agreed_prices": {
            "sku": ("matnr",),
            "proveedor": ("lifnr",),
            "nombre_proveedor": ("name1_lifnr",),
            "precio_pactado": ("kbetr", "netpr_contract"),
            "moneda": ("waers",),
        },
        "kardex": {
            "hospital_id": ("werks",),
            "bodega": ("lgort",),
            "sku": ("matnr",),
            "ven_class": ("ven_sap", "abc_ven_sap"),
            "lot_id": ("charg",),
            "quantity": ("labst", "clabs"),
            "daily_demand": ("consumo_diario_sap",),
            "days_to_expiry": ("dte_sap", "restlaufzeit"),
            "unit_cost_clp": ("verpr",),
        },
        "movements": {
            "hospital_id": ("werks",),
            "bodega": ("lgort",),
            "sku": ("matnr",),
            "fecha": ("budat",),
            "tipo_movimiento": ("bwart",),
            "cantidad": ("menge",),
        },
        "consignment_1way": {
            "case_id_anon": ("falnr_anon", "case_sap_anon"),
            "pabellon": ("op_saal_sap", "pabellon_sap"),
            "sku": ("matnr",),
            "udi_lot": ("charg",),
            "proveedor": ("lifnr",),
            "nombre_proveedor": ("name1_lifnr",),
            "qty_used_or": ("menge_op_sap",),
            "qty_billed_patient_account": ("menge_cta_sap",),
            "qty_invoiced_vendor": ("fkimg", "menge_fac_sap"),
            "contract_unit_price_clp": ("kbetr",),
            "invoiced_unit_price_clp": ("netpr_inv_sap", "wrbtr_unit_sap"),
            "moneda": ("waers",),
        },
        "or_usage": {
            "case_id_anon": ("falnr_anon", "case_sap_anon"),
            "pabellon": ("op_saal_sap", "pabellon_sap"),
            "sku": ("matnr",),
            "udi_lot": ("charg",),
            "proveedor": ("lifnr",),
            "nombre_proveedor": ("name1_lifnr",),
            "qty_used_or": ("menge_op_sap",),
            "contract_unit_price_clp": ("kbetr",),
            "moneda": ("waers",),
        },
        "account_charges": {
            "case_id_anon": ("falnr_anon", "case_sap_anon"),
            "pabellon": ("op_saal_sap", "pabellon_sap"),
            "sku": ("matnr",),
            "qty_billed_patient_account": ("menge_cta_sap",),
        },
        "vendor_invoices": {
            "invoice_id": ("belnr",),
            "invoice_date": ("budat",),
            "case_id_anon": ("falnr_anon", "case_sap_anon"),
            "pabellon": ("op_saal_sap", "pabellon_sap"),
            "sku": ("matnr",),
            "udi_lot": ("charg",),
            "proveedor": ("lifnr",),
            "nombre_proveedor": ("name1_lifnr",),
            "qty_invoiced_vendor": ("fkimg", "menge_fac_sap"),
            "invoiced_unit_price_clp": ("netpr_inv_sap", "wrbtr_unit_sap"),
            "contract_unit_price_clp": ("kbetr",),
            "moneda": ("waers",),
        },
    },
}


@dataclass(frozen=True)
class ProfileSpec:
    """Resolved concrete ERP profile specification for a single internal table."""

    profile: str
    table_kind: str
    alias_map: dict[str, tuple[str, ...]]
    required_cols: tuple[str, ...]
    structural_cols: tuple[str, ...] | None
    corporate_rut_cols: tuple[str, ...]
    outflow_movement_types: frozenset[str]


def normalize_column_key(name: str) -> str:
    """Normalize a column header key identically to valar.core.intake._norm_col_key."""
    decomposed = unicodedata.normalize("NFKD", name.strip())
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()
    return _COL_SEP_RE.sub("_", stripped)


def _merge_alias_map(
    base: Mapping[str, tuple[str, ...]],
    extensions: Mapping[str, tuple[str, ...]],
) -> dict[str, tuple[str, ...]]:
    merged: dict[str, tuple[str, ...]] = {}
    for canonical, aliases in base.items():
        ext_aliases = extensions.get(canonical, ())
        merged[canonical] = tuple(dict.fromkeys([*aliases, *ext_aliases]))
    return merged


def _build_exclusive_signatures() -> dict[str, dict[str, frozenset[str]]]:
    """Compute exclusive normalized signature header sets per (table_kind, candidate_profile)."""
    by_table: dict[str, dict[str, frozenset[str]]] = {}
    for table_kind in INTERNAL_TABLE_KINDS:
        generic_keys = {
            normalize_column_key(item)
            for canon, aliases in _GENERIC_ALIAS_MAPS[table_kind].items()
            for item in (canon, *aliases)
        }
        raw_ext_sets: dict[str, set[str]] = {}
        for prof in _AUTO_CANDIDATE_PROFILES:
            ext_map = _ERP_EXTENSIONS[prof][table_kind]
            raw_ext_sets[prof] = {
                normalize_column_key(alias)
                for aliases in ext_map.values()
                for alias in aliases
                if normalize_column_key(alias) not in generic_keys
            }
        exclusive: dict[str, frozenset[str]] = {}
        for prof in _AUTO_CANDIDATE_PROFILES:
            other_keys: set[str] = set()
            for other_prof, other_set in raw_ext_sets.items():
                if other_prof != prof:
                    other_keys |= other_set
            exclusive[prof] = frozenset(raw_ext_sets[prof] - other_keys)
        by_table[table_kind] = exclusive
    return by_table


_EXCLUSIVE_SIGNATURES: dict[str, dict[str, frozenset[str]]] = _build_exclusive_signatures()


def _validate_table_kind(table_kind: str) -> None:
    if table_kind not in _INTERNAL_TABLE_KIND_SET:
        raise ValueError("Unsupported internal table_kind")


def _validate_requested_profile(profile: str) -> None:
    if profile not in _SUPPORTED_PROFILE_SET:
        raise ValueError("Unsupported erp_profile")


def resolve_erp_profile(
    headers: Sequence[str],
    table_kind: str,
    requested_profile: str = "auto",
) -> str:
    """Resolve concrete ERP profile ('generic'|'medisyn'|'trakcare'|'sap') from headers.

    When ``requested_profile == "auto"``, scores normalized headers against the
    exclusive signature sets of ``medisyn``, ``trakcare``, and ``sap`` for the target
    ``table_kind``. Picks the unique top-scoring profile when ``max_score >= 1``;
    otherwise falls back deterministically to ``"generic"``.
    """
    _validate_table_kind(table_kind)
    _validate_requested_profile(requested_profile)
    if requested_profile != "auto":
        return requested_profile

    header_keys = {normalize_column_key(h) for h in headers if h and h.strip()}
    if not header_keys:
        return "generic"

    sigs = _EXCLUSIVE_SIGNATURES[table_kind]
    scores = {prof: len(header_keys & sigs[prof]) for prof in _AUTO_CANDIDATE_PROFILES}
    max_score = max(scores.values())
    if max_score < 1:
        return "generic"

    winners = [prof for prof, score in scores.items() if score == max_score]
    if len(winners) != 1:
        return "generic"
    return winners[0]


def get_profile_spec(table_kind: str, profile: str) -> ProfileSpec:
    """Return concrete ProfileSpec (alias map, structural/RUT guard cols, outflows).

    ``profile`` must be a resolved concrete profile (``generic``, ``medisyn``,
    ``trakcare``, or ``sap``). Use ``resolve_erp_profile`` or ``resolve_file_profile``
    first when handling ``"auto"``.
    """
    _validate_table_kind(table_kind)
    if profile not in _CONCRETE_ERP_PROFILES:
        raise ValueError("profile must be a resolved concrete ERP profile")

    base_map = _GENERIC_ALIAS_MAPS[table_kind]
    if profile == "generic":
        alias_map = dict(base_map)
    else:
        alias_map = _merge_alias_map(base_map, _ERP_EXTENSIONS[profile][table_kind])

    if table_kind in _CORPORATE_RUT_TABLE_KINDS:
        corp_candidates: list[str] = []
        for vendor_canon in ("proveedor", "nombre_proveedor"):
            if vendor_canon in alias_map:
                corp_candidates.append(vendor_canon)
                corp_candidates.extend(alias_map[vendor_canon])
        corporate_rut_cols = tuple(dict.fromkeys(corp_candidates))
    else:
        corporate_rut_cols = ()

    structural_cols: tuple[str, ...] | None
    if table_kind == "po_pareto":
        structural_cols = tuple(
            dict.fromkeys(
                [
                    *corporate_rut_cols,
                    *_PARETO_EXTRA_STRUCTURAL_COLS,
                    *(alias for canon, aliases in alias_map.items() for alias in (canon, *aliases)),
                ]
            )
        )
    else:
        structural_cols = None

    outflows = (
        _PROFILE_OUTFLOW_MOVEMENT_TYPES[profile] if table_kind == "movements" else frozenset()
    )

    return ProfileSpec(
        profile=profile,
        table_kind=table_kind,
        alias_map=alias_map,
        required_cols=_REQUIRED_COLS_BY_TABLE[table_kind],
        structural_cols=structural_cols,
        corporate_rut_cols=corporate_rut_cols,
        outflow_movement_types=outflows,
    )


def resolve_file_profile(
    path: Path,
    table_kind: str,
    requested_profile: str = "auto",
    *,
    sheet_name: str | None = None,
) -> tuple[str, list[str], ProfileSpec]:
    """Read validated headers first (AUD-004) and resolve the concrete ProfileSpec.

    Returns ``(file_format, headers, profile_spec)`` BEFORE any data rows are read so
    downstream modules pass exact profile-derived ``structural_cols`` and
    ``allow_corporate_rut_in_cols`` to ``read_table_safe``.
    """
    _validate_table_kind(table_kind)
    _validate_requested_profile(requested_profile)
    file_format, headers = read_table_headers_safe(Path(path), sheet_name=sheet_name)
    resolved = resolve_erp_profile(headers, table_kind, requested_profile)
    spec = get_profile_spec(table_kind, resolved)
    return file_format, headers, spec


__all__ = [
    "INTERNAL_TABLE_KINDS",
    "ProfileSpec",
    "SUPPORTED_ERP_PROFILES",
    "get_profile_spec",
    "normalize_column_key",
    "resolve_erp_profile",
    "resolve_file_profile",
]
