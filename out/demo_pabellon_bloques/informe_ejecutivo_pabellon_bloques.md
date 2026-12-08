# Informe Ejecutivo de Productividad de Pabellón y Bloques Quirúrgicos (Nivel 0 / Solo Lectura)

**Conservación Matemática (`I1..I5`):** `|Δ| = 0` verificada fail-closed · **Bloques auditados:** `6` · **Minutos asignados:** `2640 min` · Cero PHI / Cero RUT

## 1. Conservación de Minutos e Indicadores de Capacidad
- Minutos ocupados en bloque: **`1130 min`** (utilización en bloque: **`42.80%`**, utilización total incl. anticipado/sobretiempo: `44.70%`).
- Descomposición de capacidad asignada (`2640 min`): ocupado `1130 min` + atraso primer caso `255 min` + recambio `155 min` + tiempo muerto `870 min` + suspensiones netas `230 min`.
- Extensiones fuera de ventana: inicio anticipado `10 min` (ocupado `10 min`) | sobretiempo total `40 min` (ocupado `40 min`).
- Solapamiento crudo detectado (`I3`): `0 min` | Casos realizados: `11` | Casos suspendidos: `3`.

## 2. Taxonomía Causal de Suspensiones (Cerrada, Sin Texto Crudo)
- Minutos perdidos por `CEYE_ESTERILIZACION`: **`50 min`** | `INSUMO_CAJA_CONSIGNACION`: **`90 min`** | `OTRA_OPERATIVA`: `90 min`.
- Minutos de ranura suspendida recuperados por otro caso (`I4`): `40 min`.

## 3. Inicio Primer Caso (FCOTS), Recambios y Buffers DBR
- Tasa FCOTS (tolerancia `10 min`): `60.00%` (`3/5` bloques a tiempo).
- Recambios inter-caso evaluados: `6` | Recambios sobre alerta (`>45 min`): **`1`**.
- Buffers DBR pre-quirúrgicos: CEYE `T-180` `2/14` quiebres | Consignación `T-120` `1/14` quiebres (celdas de buffer inválidas omitidas: `0`).

## 4. Integridad, Safe-Staging y Plan de Acciones
- Integridad operativa: `1` alertas `STALE_NODE` | `1` alertas `ANOMALY_DROP` sobre minutos asignados.
- Cuarentena trazable (`I5`, cero valores crudos, hoja `Cuarentena` en `informe_ejecutivo_pabellon_bloques.xlsx`): `0` filas (sin cuarentenas).
- `10` borradores auditables (`TTL 900s`, `READ_ONLY_DRAFT_NO_AUTOWRITE`) sellados en `or_block_audit_events.jsonl` (`3` sobres válidos `event-envelope/1`).
- Plan priorizado emitido en `acciones_productividad_pabellon.csv` (`13` hallazgos) y cuaderno ejecutivo `informe_ejecutivo_pabellon_bloques.xlsx` (`7` hojas).
