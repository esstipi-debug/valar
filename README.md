# Valar (`v0.7.0`)

**Motor determinista de auditoría operativa clínica · Cero PHI · Cero SaMD · Cuadratura exacta `|Δ| = 0` · Sin dependencias externas (`dependencies = []`, Python `>= 3.11`)**

Valar audita abastecimiento clínico, inventario de farmacia, consignaciones de pabellón y **productividad de bloques quirúrgicos (Módulo `A3`)** a partir de exportaciones administrativas existentes (`.csv` y `.xlsx` sin macros), sin integrarse al ERP/HIS ni procesar datos de pacientes. Diseñado para **CFO, COO, Dirección Médica, Gerencia de Operaciones/Abastecimiento, Jefatura de Pabellón/CEYE y CISO/TI** de clínicas privadas que requieren evidencia operativa y financiera conciliada, trazable y auditable en 48 horas.

---

## Qué problema resuelve

En operación diaria, el margen y la capacidad quirúrgica suelen erosionarse en cinco puntos donde la información vive fragmentada entre compras, farmacia, pabellón, CEYE y facturación:

| Fuga operativa silenciosa | Qué ocurre hoy en clínica | Qué entrega Valar |
| :--- | :--- | :--- |
| **Sobreprecios y errores de empaque en compras (`CLP` / `UF` / `USD`)** | Órdenes de compra emitidas sobre precio convenio, dispersión entre bodegas y falsas alertas causadas por diferencias caja vs. unidad. | Contraste determinista contra convenios multi-moneda, separación explícita de alertas de empaque (`2x`–`6x` / `8x`) antes de disputar y Pareto exacto de gasto. |
| **Vencimientos y quiebres FEFO en farmacia y bodegas** | Stock próximo a vencer sin redistribución oportuna, mermas mezcladas con inventario usable y quiebres en insumos críticos (`VEN`). | Cuantificación de exposición por caducidad, segregación estricta de lotes vencidos en cuarentena, alertas de quiebre inminente en insumos vitales y traslados laterales sugeridos. |
| **Descalce en consignaciones de pabellón (1 vía o 3 vías)** | Insumos usados en pabellón sin cargo a cuenta, facturas de proveedores sobre tarifa pactada o cobros sin consumo respaldado. | Conciliación de 1 vía o 3 vías (uso pabellón vs. cargos a cuenta vs. facturas de consignación y convenios), aislando brechas de registro operativo del monto recuperable. |
| **Capacidad perdida en pabellón y suspensiones CEYE / insumos (`Módulo A3`)** | Bloques asignados con atraso de primer caso (`FCOTS`), recambios largos, tiempo muerto, sobretiempo y suspensiones por esterilización o falta de caja/insumos mezclados en planillas manuales. | Conservación exacta de minutos (`\|Δ\| = 0`, identidades `I1..I5`) por bloque-día, taxonomía causal cerrada (`CEYE_ESTERILIZACION`, `INSUMO_CAJA_CONSIGNACION`, `OTRA_OPERATIVA`) sin texto crudo, auditoría retrospectiva de buffers `T-180`/`T-120` y valorización CLP estrictamente opcional/paramétrica. |
| **Fricción de TI, privacidad y gobernanza** | Integraciones ERP/HIS toman meses, las planillas manuales pierden trazabilidad y cualquier cruce cercano a datos clínicos eleva riesgo regulatorio. | Ejecución 100% offline en modo solo lectura, bloqueo automático de datos de pacientes (`Cero PHI / Cero SaMD` y `Cero RUT` estricto en `A3`), cadena SHA-256 verificable y aprobación humana encadenada. |

---

## Cómo funciona sin tocar el ERP ni datos de pacientes

```mermaid
flowchart LR
  A["1. Exportes pasivos (.csv / .xlsx sin macros)"] --> B["2. Pre-vuelo solo lectura y barrera Cero PHI"]
  B --> C["3. Motor determinista Decimal (|Δ| = 0)"]
  C --> D["4. Libro Excel ejecutivo + cadena SHA-256 + firma humana"]
```

1. **Exportes pasivos sin integración TI:** La clínica entrega únicamente exportaciones tabulares estándar de compras, precios convenio, Kardex, movimientos, consignación o bloques de pabellón (`.csv` o `.xlsx` sin macros). Valar nunca se conecta ni escribe en el ERP, HIS o sistema de pabellón.
2. **Pre-vuelo y barrera fail-closed (`Cero PHI / Cero SaMD`):** Antes de calcular, el motor inspecciona nombres de hoja, encabezados y celdas. Si detecta cualquier identificador de paciente, ficha clínica, recurso clínico nominal, marcador de software médico o macro embebida, detiene la ejecución de inmediato.
3. **Motor determinista con cuadratura exacta (`|Δ| = 0`):** Todo cálculo financiero, de unidades y de minutos utiliza aritmética exacta (`Decimal`, prohibiendo `float` de Python) y separa automáticamente los registros inválidos en una hoja de cuarentena sin exponer valores crudos.
4. **Entregables ejecutivos con control humano:** Se emiten libros Excel listos para gestión, acciones priorizadas y borradores solo lectura sellados con huella criptográfica SHA-256 (`event-envelope/1`). Ninguna acción se ejecuta sin firma humana registrada (`HUMAN_SIGNOFF`).

---

## Qué recibe la gerencia en 48 horas

Cada corrida produce un paquete cerrado, reproducible y verificable offline:

- **Libro Excel ejecutivo multi-hoja (`.xlsx`)** generado sin dependencias externas y con neutralización automática de fórmulas:
  - **Auditoría clínica integral (`informe_ejecutivo_clinica_48h.xlsx` — 7 pestañas):** `Resumen`, `Sobreprecios`, `Empaques_Sospechosos`, `Kardex_FEFO`, `Consignacion_OR`, `Acciones_Recuperacion` y `Cuarentena`.
  - **Auditoría de consignación de pabellón (`informe_ejecutivo_consignacion.xlsx` — 5 pestañas):** `Resumen`, `Hallazgos_OR`, `Brechas_Sin_Uso`, `Acciones_Recuperacion` y `Cuarentena`.
  - **Auditoría de productividad de bloques quirúrgicos — Módulo `A3` (`informe_ejecutivo_pabellon_bloques.xlsx` — 7 pestañas):** `Resumen`, `Bloques_Dia`, `Suspensiones`, `Recambios_y_Atrasos`, `Buffers_DBR`, `Acciones_Productividad` y `Cuarentena`.
- **Informe ejecutivo (`.md`) y respaldo estructurado (`.json`):** Resumen conciliado (`|Δ| = 0`) que distingue explícitamente la exposición recuperable o los minutos conservados de las alertas de control operativo.
- **Plan de acciones priorizadas (`acciones_recuperacion_clinica.csv` / `acciones_productividad_pabellon.csv`):** Hallazgos ordenados por criticidad (`P1_CRITICA`, `P2_ALTA`, `P3_REVISION`) con ámbito, impacto cuantificado y responsable sugerido.
- **Cadena auditable SHA-256 y registro de firma humana (`*_events.jsonl` + `*_safe_staging_drafts.json`):** Sellado previo de todos los archivos de entrada, borradores solo lectura con vigencia (`TTL 900s`) y registro inmutable de decisiones gerenciales (`APPROVE` / `REJECT` / `DEFER`) verificable mediante `valar verify`.

> **Nota sobre ejemplos incluidos en este repositorio:** Los reportes en [`out/demo_clinica_48h/`](out/demo_clinica_48h/informe_ejecutivo_clinica_48h.md), [`out/demo_consignacion_3way/`](out/demo_consignacion_3way/informe_ejecutivo_consignacion.md), [`out/demo_pabellon_bloques/`](out/demo_pabellon_bloques/informe_ejecutivo_pabellon_bloques.md) y [`out/demo_red_chile/`](out/demo_red_chile/minuta_capacidad_red.md) son **demostraciones sintéticas reproducibles** ejecutadas sobre las plantillas anónimas de [`plantillas_operador/`](plantillas_operador/plantilla_compras_clinica_anon.csv) (y datos públicos agregados DEIS REM-20 para el módulo de capacidad de camas). No corresponden a datos de clientes reales ni constituyen estimaciones garantizadas de ahorro.

---

## Seguridad y gobierno desde el diseño

Valar separa estrictamente los controles **implementados y verificados hoy (`IMPL` — Etapa 1)** de la arquitectura futura no construida (**`SPEC / FUTURO` — Etapas 2 y 3**):

1. **Barrera Cero PHI / Cero SaMD / Cero RUT personal (y Cero RUT absoluto en `A3`):** Escaneo normalizado de hojas, encabezados (incluso en tablas vacías) y celdas. Bloquea identificadores clínicos, recursos FHIR de paciente y RUT de personas naturales; en abastecimiento solo admite RUT jurídico (`>= 50.000.000`) en columnas explícitas de proveedor hasheado con SHA-256 en memoria, y en el Módulo `A3` (`or_block_sync`) bloquea **todo** RUT sin excepción jurídica.
2. **Superficie mínima offline (`dependencies = []`):** Código en biblioteca estándar pura de Python `>= 3.11`, sin llamadas de red ni escritura en sistemas productivos. Rechaza `.xls`/`.xlsm`, macros VBA, entidades XXE y bombas Zip/XML, y neutraliza inyección de fórmulas en `.xlsx` y `.csv`.
3. **Cadena criptográfica endurecida y cuarentena sanitizada:** Sellado SHA-256 de entradas, verificación offline (`event-envelope/1`), registro encadenado de aprobaciones humanas (`valar signoff`) con precisión sub-segundo UTC en bordes TTL y validación semántica integral de cadenas externas, allowlist cerrada ISO-4217/`UF`/`UTM` en pre-vuelo (`unrecognized_currency_rows`) y códigos enumerados de cuarentena sin filtración de contenido crudo.

Consulta la matriz completa de controles, marco regulatorio y evolución por etapas en **[`SECURITY.md`](SECURITY.md)**.

> **Declaración explícita de no-certificación (`v0.7.0`):** `Valar v0.7.0` no posee certificación ISO 27001, SOC 2 ni auditoría externa ASVS/HIPAA vigente y no procesa fichas clínicas. Sus garantías verificables hoy son arquitectónicas y comprobables directamente sobre el código fuente y las pruebas incluidas.

---

## Compatibilidad con sistemas actuales

- **Formatos admitidos:** Exportaciones tabulares `.csv` (`UTF-8` o `cp1252`, coma o punto y coma) y `.xlsx` OOXML sin macros (incluyendo seriales horarios Excel y turnos nocturnos en `A3`). Los archivos `.xls` y `.xlsm` se rechazan de forma determinista.
- **Perfiles heurísticos de encabezados ERP (`--erp-profile`):** Reconocimiento automático (`auto`) o explícito para esquemas `generic`, **Medisyn** (`medisyn`), **TrakCare** (`trakcare`) y **SAP** (`sap`) tanto en tablas de abastecimiento/consignación como en tablas de bloques quirúrgicos (`or_blocks`, `or_block_calendar`).
- **Pre-vuelo solo lectura (`valar inspect`):** Valida compatibilidad de hojas, encabezados, perfil ERP, monedas ISO-4217/`UF`/`UTM` (contador `unrecognized_currency_rows`), necesidad de calendario de bloques (`needs_block_calendar_file`) y cumplimiento Cero PHI antes de correr la auditoría (`exit 0` listo, `exit 1` bloqueado por esquema, `exit 2` error de seguridad/contrato) sin exponer valores crudos de las filas.

---

<details>
<summary>Documentación técnica para TI e ingeniería (Arquitectura, CLI y Verificación)</summary>

### Arquitectura del repositorio (`v0.7.0`)

Definición de empaquetado y política `dependencies = []` en [`pyproject.toml`](pyproject.toml); punto de entrada CLI en [`src/valar/cli.py`](src/valar/cli.py).

```text
valar/
├── src/valar/
│   ├── core/                         # Núcleo neutro (stdlib pura, cero imports de módulos, cero floats)
│   │   ├── intake.py                 # Lectura CSV y .xlsx OOXML sin macros, escaneo de hojas/encabezados
│   │   ├── xlsx_writer.py            # Escritor .xlsx puro stdlib (formula-safe, validación pre-I/O, atómico)
│   │   ├── guards.py                 # Barreras fail-closed No-PHI, No-SaMD, No-RUT y Zero-Float
│   │   ├── envelope.py               # Cadena SHA-256 event-envelope/1 (+ org_id opcional)
│   │   ├── integrity.py              # Detectores universales STALE_NODE y ANOMALY_DROP
│   │   ├── staging.py                # Borradores SAFE_STAGING (TTL 900s) y ledger HUMAN_SIGNOFF endurecido
│   │   └── gates.py                  # Sellado SHA-256 de entradas y compuerta binaria de validación 14 días
│   ├── modules/
│   │   ├── supply_clinic/            # Módulo abastecimiento/consignación: Pareto, dispersión CLP/UF/USD,
│   │   │   │                         # Kardex VEN/FEFO + movimientos, consignación OR 1-vía y 3-vías, libros .xlsx
│   │   │   ├── erp_profiles.py       # Perfiles heurísticos (auto, generic, medisyn, trakcare, sap)
│   │   │   ├── quarantine.py         # Clasificador sanitizado de filas en cuarentena con precedencia fija
│   │   │   ├── inspector.py          # Pre-vuelo solo lectura fail-closed (allowlist cerrada ISO-4217/UF/UTM)
│   │   │   └── ...                   # pareto_spend, price_dispersion, kardex_fefo, or_consignment, clinic_audit
│   │   ├── or_block_sync/            # Módulo A3: Productividad de pabellón y bloques quirúrgicos (|Δ|=0 I1..I5)
│   │   │   ├── erp_profiles.py       # Perfiles heurísticos ERP para or_blocks y or_block_calendar (No-RUT estricto)
│   │   │   ├── quarantine.py         # Clasificador de 14 motivos en precedencia estricta sin texto crudo
│   │   │   ├── time_math.py          # Pipeline en segundos enteros/Decimal, turnos nocturnos, Excel 24:00, sweep-line
│   │   │   ├── block_audit.py        # Rollups, taxonomía cerrada CEYE/insumos/otra, buffers DBR T-180/T-120
│   │   │   ├── inspector.py          # Pre-vuelo solo lectura (`or_blocks`, `or_block_calendar`)
│   │   │   └── orchestrator.py       # Cadena event-envelope/1, SAFE_STAGING, .xlsx (7 hojas), .md, .csv, .json
│   │   └── capacity_beds/            # Módulo secundario congelado en verde: camas agregadas + FHIR US-SAFR
│   └── cli.py                        # CLI unificada sin servidor (`python -m valar ...`)
├── plantillas_operador/              # Plantillas CSV anónimas (abastecimiento, consignación, bloques A3, tracker)
├── data/reference/                   # Datos públicos agregados DEIS REM-20, MANIFEST_SHA256 y prueba modularidad
├── out/                              # Demostraciones sintéticas reproducibles (4 cadenas verificadas + 3 libros .xlsx)
├── tests/                            # Suite de pruebas unitarias, de invariantes, seguridad, A3 y CLI
├── SECURITY.md                       # Arquitectura de seguridad y estándares en 3 etapas (IMPL vs SPEC / FUTURO)
└── pyproject.toml                    # Metadatos Python >= 3.11 y dependencies = []
```

Manifiesto criptográfico de datos de referencia públicos en [`data/reference/MANIFEST_SHA256.json`](data/reference/MANIFEST_SHA256.json).

### Inicio rápido CLI (Windows PowerShell, `PYTHONPATH=src`)

```powershell
$env:PYTHONPATH = "src"

# 1. Pre-vuelo solo lectura (CSV o .xlsx sin macros; exit 0=listo, 1=bloqueado, 2=error seguridad/contrato)
python -m valar inspect `
  --file plantillas_operador/plantilla_compras_clinica_anon.csv `
  --kind po `
  --erp-profile auto

python -m valar inspect `
  --file plantillas_operador/plantilla_bloques_pabellon_anon.csv `
  --kind or_blocks `
  --erp-profile auto

# 2. Auditoría clínica integral 48h (emite informe_ejecutivo_clinica_48h.xlsx de 7 hojas + .md/.csv/.json/.jsonl)
python -m valar clinic-audit `
  --po-csv plantillas_operador/plantilla_compras_clinica_anon.csv `
  --agreed-prices-csv plantillas_operador/plantilla_precios_convenio_clinica_anon.csv `
  --kardex-csv plantillas_operador/plantilla_kardex_farmacia_ven_anon.csv `
  --movements-csv plantillas_operador/plantilla_movimientos_kardex_anon.csv `
  --consignment-csv plantillas_operador/plantilla_consignacion_pabellon_anon.csv `
  --erp-profile auto `
  --out-dir out/demo_clinica_48h

# 3. Auditoría autónoma de consignación de pabellón 3-vías (emite informe_ejecutivo_consignacion.xlsx de 5 hojas)
python -m valar consignment-audit `
  --or-usage-csv plantillas_operador/plantilla_uso_pabellon_anon.csv `
  --account-charges-csv plantillas_operador/plantilla_cargos_cuenta_anon.csv `
  --vendor-invoices-csv plantillas_operador/plantilla_facturas_consignacion_anon.csv `
  --agreed-prices-csv plantillas_operador/plantilla_precios_convenio_clinica_anon.csv `
  --erp-profile auto `
  --out-dir out/demo_consignacion_3way

# 4. Módulo A3: Auditoría de productividad de bloques quirúrgicos y suspensiones CEYE/insumos (7 hojas .xlsx, |Δ| = 0)
python -m valar or-block-audit `
  --or-blocks-csv plantillas_operador/plantilla_bloques_pabellon_anon.csv `
  --block-calendar-csv plantillas_operador/plantilla_calendario_bloques_pabellon_anon.csv `
  --erp-profile auto `
  --out-dir out/demo_pabellon_bloques

# 5. Registrar decisión humana HUMAN_SIGNOFF sobre un borrador Safe-Staging (ejecutar sobre copia de trabajo; exit 0/1/2)
python -m valar signoff `
  --events-jsonl out/demo_pabellon_bloques/or_block_audit_events.jsonl `
  --drafts-json out/demo_pabellon_bloques/or_block_safe_staging_drafts.json `
  --draft-id <DRAFT_ID_DESDE_DRAFTS_JSON> `
  --decision APPROVE `
  --actor-id COO_CLINICA `
  --reason "Mitigacion de suspensiones CEYE aprobada"

# 6. Módulo secundario congelado en verde: capacidad agregada de camas (DEIS REM-20 + FHIR R4 MeasureReport US-SAFR)
python -m valar bed-audit `
  --deis-csv data/reference/deis_rem20_chile_2025_2026.csv `
  --out-dir out/demo_red_chile

# 7. Verificar integridad criptográfica de las cadenas event-envelope/1 (incluyendo SAFE_STAGING y HUMAN_SIGNOFF)
python -m valar verify --events-jsonl out/demo_clinica_48h/clinic_audit_events.jsonl
python -m valar verify --events-jsonl out/demo_consignacion_3way/consignment_audit_events.jsonl
python -m valar verify --events-jsonl out/demo_pabellon_bloques/or_block_audit_events.jsonl
python -m valar verify --events-jsonl out/demo_red_chile/bed_audit_events.jsonl

# 8. Evaluar compuerta de validación sobre plantilla anónima de 14 días
python -m valar score-gate `
  --tracker plantillas_operador/plantilla_tracker_validacion_14d_anon.csv `
  --as-of 2026-12-07
```

*(Opciones adicionales disponibles en CLI: `--erp-profile auto|generic|medisyn|trakcare|sap`, `--uf-clp <DECIMAL>`, `--usd-clp <DECIMAL>`, `--org-id <ID>` en `clinic-audit` y `consignment-audit`; `--block-calendar-csv`, `--sheet`, `--calendar-sheet`, `--fcots-tolerance-min`, `--turnover-target-min`, `--turnover-alert-min`, `--idle-cost-clp-hr`, `--overtime-cost-clp-hr`, `--org-id` en `or-block-audit`; `--kind po|agreed_prices|kardex|movements|consignment|or_usage|account_charges|vendor_invoices|or_blocks|or_block_calendar` y `--sheet <NOMBRE>` en `inspect`; `--as-of <ISO_UTC>` y `--drafts-json <RUTA>` en `signoff`; `--cutoff <YYYY-MM-DD>` en `score-gate`. Todos los flags tabulares aceptan `.csv` y `.xlsx` sin macros.)*

### Suite de verificación

```powershell
python -m pytest -q
python -m ruff check src tests
python -m mypy src/valar --ignore-missing-imports
```

*(Nota: la prueba opcional de estrés Pareto sobre un corte externo de órdenes hospitalarias públicas se omite automáticamente salvo que se defina la variable de entorno `VALAR_PUBLIC_HOSP_CSV` apuntando al archivo local correspondiente.)*

</details>
