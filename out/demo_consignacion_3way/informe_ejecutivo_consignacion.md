# Informe Ejecutivo Auditoría de Consignación de Pabellón (Nivel 0 / Solo Lectura)

**Modalidad:** `separate_3way` | **Exposición Recuperable Detectada:** **`$2,970,000 CLP`** (`|Δ| = 0` · Cero PHI)

## 1. Conciliación Financiera de Pabellón
- Total facturado por proveedores (CLP): `$7,770,000 CLP` | Valor autorizado según convenio: `$7,130,000 CLP`.
- Fuga por consumo en pabellón no cargado a cuenta (`UNBILLED_OR_CONSUMPTION`): **`$2,330,000 CLP`**.
- Sobreprecio en factura de consignación (`CONSIGNMENT_INVOICE_OVERCHARGE`): **`$220,000 CLP`**.
- Cobro proveedor sin uso registrado (`PHANTOM_VENDOR_INVOICE`): **`$420,000 CLP`**.
- Facturado sin precio convenio de referencia (`MISSING_CONTRACT_PRICE`): `$0 CLP`.

## 2. Control Operativo Separado
- Brechas cuenta > uso registrado (`UNLOGGED_BILL_OR_GAP`, excluido del monto recuperable): `1` casos.

## 3. Acciones Safe-Staging, Cuarentena y Plan de Recuperación
- `4` borradores auditables (`TTL 900s`, `READ_ONLY_DRAFT_NO_AUTOWRITE`) sellados como registro `SAFE_STAGING` en `consignment_audit_events.jsonl` (`3` sobres válidos).
- Plan de acciones priorizadas emitido en `acciones_recuperacion_clinica.csv` (`5` hallazgos) y cuaderno ejecutivo multi-hoja `informe_ejecutivo_consignacion.xlsx` (`5` hojas).
- Cuarentena trazable (hoja `Cuarentena` en `informe_ejecutivo_consignacion.xlsx`, cero valores crudos): `0` filas cuarentenadas.
