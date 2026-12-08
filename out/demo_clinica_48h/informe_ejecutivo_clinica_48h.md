# Informe Ejecutivo Auditoría Clínica 48h (Nivel 0 / Solo Lectura)

**Exposición Total Recuperable / Controlable Detectada:** **`$3,632,000 CLP`** (`|Δ| = 0` · Cero PHI · Borradores con Firma Humana)

## 1. Concentración de Gasto (Pareto)
- Gasto CLP válido auditado: `$6,539,000 CLP` en `10` líneas (`8` SKUs).
- El Top 10% de SKUs concentra **`21.79%`** del gasto (`1/8`).

## 2. Sobreprecios, Empaques y Dispersión entre Bodegas
- Sobreprecio fuera de convenio: **`$107,000 CLP`** (`2` líneas).
- Sospechas de empaque 2x–6x (`PACK_MISMATCH_SUSPECT`, excluidas del monto recuperable hasta validar unidad): `0` líneas (referencia separada: `$0 CLP`).
- Alertas vetadas por posible error caja vs. unidad (`PACK_MISMATCH_VETO`): `1` | SKUs con dispersión entre bodegas: `2`.

## 3. Farmacia & Bodegas (VEN / FEFO)
- Exposición por caducidad recuperable: **`$555,000 CLP`** (`280` u).
- Lotes vencidos en cuarentena (`EXPIRED_LOT_QUARANTINE`, merma excluida de traslados y del monto recuperable): `0` lotes (`0` u · `$0 CLP`).
- Alertas de quiebre inminente en insumos VITAL (`STOCKOUT_IMMINENT_VITAL`): `1` | Traslados laterales FEFO propuestos: `1`.
- Movimientos provistos como respaldo (`plantilla_movimientos_kardex_anon.csv`, ventana `10` días) pero no requeridos: todos los `5` SKU-bodega incluyeron `daily_demand` explícito en el Kardex.

## 4. Pabellón & Consignaciones (consolidated_1way)
- Fuga por consumo en pabellón no cargado a cuenta: **`$2,330,000 CLP`**.
- Sobreprecio en factura consignación: **`$220,000 CLP`** | Cobro proveedor sin uso registrado (`PHANTOM`): **`$420,000 CLP`**.
- Facturado sin referencia de precio convenio (`MISSING_CONTRACT_PRICE`): `$0 CLP`.
- Brechas de registro cuenta > uso pabellón (`UNLOGGED_BILL_OR_GAP`, control operativo excluido del monto recuperable): `0` casos.

## 5. Acciones Safe-Staging, Cuarentena y Plan de Recuperación
- `7` borradores auditables (`TTL 900s`, `READ_ONLY_DRAFT_NO_AUTOWRITE`) sellados como registro `SAFE_STAGING` en cadena `event-envelope/1` (`6` sobres válidos).
- Plan de acciones priorizadas emitido en `acciones_recuperacion_clinica.csv` (`12` hallazgos) y cuaderno ejecutivo multi-hoja `informe_ejecutivo_clinica_48h.xlsx` (`7` hojas).
- Cuarentena trazable (hoja `Cuarentena` en `informe_ejecutivo_clinica_48h.xlsx`, cero valores crudos): `0` filas cuarentenadas.
