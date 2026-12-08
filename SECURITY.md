# Arquitectura de Seguridad, Privacidad y Estándares en 3 Etapas (`Valar v0.7.0`)

**Destinatarios:** Gerencia de TI, CISO, Oficial de Cumplimiento y Dirección Médica / Clínica  
**Principio rector:** Separación taxativa entre lo **implementado y verificado hoy (`IMPL`)** y la **especificación futura aún no construida (`SPEC / FUTURO`)**. `Valar v0.7.0` no declara certificaciones inexistentes ni controles que no existan en código.

---

## Matriz comparativa de etapas

| Etapa | Estado en `v0.7.0` | Datos admitidos | Modelo de despliegue | Controles / Estándares clave |
| :--- | :---: | :--- | :--- | :--- |
| **Etapa 1** | **`IMPL` (hoy)** | **Cero PHI / Cero SaMD** (solo OC, convenios, Kardex, consignación, bloques anónimos de pabellón o censos agregados) | **Nivel 0 / 1 offline local** (`dependencies = []`, solo lectura, cero escritura ERP/HIS) | Fail-closed No-PHI/No-SaMD/No-RUT (sin excepción jurídica en `A3`), lector y escritor OOXML `.xlsx` puro stdlib (formula-safe, pre-I/O, atómico), pre-vuelo `valar inspect` (`as_keys=True`, allowlist cerrada ISO-4217/`UF`/`UTM`), cuarentena sanitizada sin fuga cruda, `event-envelope/1` + `SAFE_STAGING` + `HUMAN_SIGNOFF` endurecido (precisión sub-segundo UTC y verificación semántica integral en cadenas externas), `org_id` opcional, FHIR R4 agregado `MeasureReport` US-SAFR. |
| **Etapa 2** | **`SPEC / FUTURO`** *(no construido)* | **Sin datos de pacientes** (operación multi-organización en nube/VPC) | Servicio nube / VPC dedicado sobre Core sin reescribirlo | PostgreSQL RLS (`org_id`) + AES-256, FastAPI + Pydantic, OIDC + MFA + RBAC, controles aplicables **OWASP ASVS 5.0 (Nivel 2)**, respaldo WORM (`Object Lock`) en nube ISO 27001 / SOC 2. |
| **Etapa 3** | **`SPEC / FUTURO`** *(no construido)* | **Solo bajo contrato** con datos nominales de paciente | Arquitectura segregada con Bóveda de Identidad | Bóveda (`patient_token`) + KMS/Vault, **Ley 20.584 / D.S. 41** (retención 15 años), **Ley 21.719** (prorrogada al `2027-10-15` por **Ley 21.855**), **HIPAA** (y BAA si aplica), **OWASP ASVS 5.0** reforzado, **HL7 FHIR R4 / CL Core / Ley 21.668**. |

---

## Etapa 1 — `IMPL` hoy en `Valar v0.7.0` (Nivel 0 / 1 offline · Cero PHI · Cero SaMD)

1. **Superficie mínima sin dependencias externas:** `pyproject.toml` fija `dependencies = []` (Python `>= 3.11`, biblioteca estándar pura). Cero servidores web, cero llamadas de red, cero acceso a EHR/HIS/ERP y cero escritura en sistemas vivos.
2. **Frontera fail-closed No-PHI / No-SaMD / No-RUT (`src/valar/core/guards.py`):**
   - Escaneo normalizado (NFKD sin tildes ni distinción de mayúsculas/separadores) de encabezados —incluso con `0` filas—, nombres de hoja `.xlsx` (`as_keys=True`) y todas las celdas, incluyendo desbordes de columna.
   - Bloqueo de identificadores clínicos (`ds41_paciente`, `ficha_clinica`, `rut_paciente`, `diagnostico`, `mrn`, `dob`, `ssn`), marcadores `SaMD` (`triage_score`, `dosage_recommendation`) y recursos **FHIR de paciente** (`Patient`, `Encounter`, `Observation`, `Condition`, `DiagnosticReport`, `MedicationRequest`) o referencias `Patient/...`.
   - Bloqueo de **RUT chileno con y sin puntos** (incluso con sufijos operativos); en abastecimiento (`supply_clinic`) se permite **únicamente RUT jurídico (`>= 50.000.000`) en columnas explícitas de proveedor**, aplicando **hash SHA-256 en memoria** antes de emitir reportes. En el Módulo `A3` (`or_block_sync`) rige **No-RUT estricto sin excepción jurídica** en todas las columnas.
   - Aritmética determinista `Decimal` sin `float` de Python (`assert_no_floats` sobre claves y valores, `|Δ| = 0`, incluyendo conservación exacta de minutos `I1..I5` en `A3`).
3. **Ingesta segura, pre-vuelo `inspect` y cuarentena sanitizada (`core/intake.py`, `supply_clinic/inspector.py`, `or_block_sync/inspector.py`, `quarantine.py`):**
   - Acepta exclusivamente `.csv` (`UTF-8` con respaldo `cp1252`) y **`.xlsx` OOXML sin macros**; **rechaza `.xls`, `.xlsm`**, `vbaProject.bin`, `<!DOCTYPE`/`<!ENTITY` (XXE) y bombas Zip/XML (`50 MB` por miembro, `100 MB` acumulados).
   - El pre-vuelo solo lectura **`valar inspect`** escanea nombres de hoja (incluyendo `--sheet` y `--calendar-sheet` en `or-block-audit`) y encabezados con `as_keys=True`, resuelve perfiles ERP (`auto`/`generic`/`medisyn`/`trakcare`/`sap`), valida monedas contra una **allowlist cerrada ISO-4217 + `UF`/`UTM`** con contador sanitizado `unrecognized_currency_rows`, y reporta errores bloqueantes y códigos enumerados de cuarentena con **cero fuga de valores crudos de celdas** en errores, JSON o salidas CLI (`0`/`1`/`2`).
4. **Escritor OOXML `.xlsx` puro stdlib con neutralización de fórmulas (`src/valar/core/xlsx_writer.py`):**
   - Valida íntegramente en memoria (extensión `.xlsx`, cero `float`, nombres de hoja y encabezados `as_keys=True`, cero encabezados duplicados, escaneo PHI por fila y rechazo fail-closed de caracteres de control XML ilegales) **antes de cualquier I/O en disco**, escribiendo mediante archivo temporal y reemplazo atómico (`os.replace`) con SHA-256 determinista sellado en el reporte.
   - Neutraliza inyección de fórmulas (`=`, `+`, `-`, `@` o prefijos `\t`/`\r`/`\n`) en celdas de texto y encabezados tanto en `.xlsx` como en exportes `.csv` (manteniendo valores numéricos como `Decimal`/`int` nativos `t="n"`).
5. **Trazabilidad criptográfica y firma humana encadenada (`core/envelope.py`, `core/staging.py`, `valar signoff`):**
   - Sellado **SHA-256 previo de todas las entradas** (`seal_inputs`) y cadena inmutable JSONL **`event-envelope/1`** (verificable offline vía `valar verify`), con soporte de **`org_id` opcional**.
   - El bundle **`SAFE_STAGING`** sella borradores solo-lectura (`draft_id` único, `expires_at_utc`, `TTL 900s`). Las decisiones humanas (`APPROVE`/`REJECT`/`DEFER`) vía `valar signoff` se encadenan como sobres **`HUMAN_SIGNOFF`** preservando precisión sub-segundo UTC en bordes TTL, verificando `draft_canonical_sha256`, consistencia de `org_id` en toda la cadena, obligatoriedad de `expired_at_decision`, bloqueo de eventos post-terminales, `APPROVE` expirados y timestamps retrógrados por `draft_id` incluso en cadenas externas, más **verificación criptográfica profunda de `drafts_json`** (escritura atómica en cadena).
6. **Interoperabilidad agregada sin pacientes:** adaptador **HL7 FHIR R4 `MeasureReport` US-SAFR** (`src/valar/modules/capacity_beds/fhir_safr.py`, módulo congelado en verde), estrictamente limitado a conteos agregados de capacidad por establecimiento.

---

## Etapa 2 — `SPEC / FUTURO` (Primer servicio nube sin pacientes — NO implementado en `v0.7.0`)

- **Persistencia aislada:** PostgreSQL con **Row-Level Security (RLS)** anclado al `org_id` ya presente en Etapa 1 y cifrado **AES-256 en reposo** (más TLS en tránsito).
- **API tipada estricta:** **FastAPI + Pydantic** montada directamente sobre `valar.core`, `supply_clinic` y `or_block_sync` sin reescribir el núcleo determinista.
- **Control de acceso:** **OIDC + MFA + RBAC** (Keycloak / Ory o proveedor gestionado).
- **Seguridad de aplicación y respaldo inmutable:** verificación frente a controles aplicables de **OWASP ASVS 5.0 (Nivel 2)** y replicación de `event-envelope/1` hacia almacenamiento inmutable **WORM (S3 / GCS Object Lock)** sobre nube con certificaciones de infraestructura **ISO 27001 / SOC 2**.

---

## Etapa 3 — `SPEC / FUTURO` (Solo bajo contrato con datos nominales de paciente — NO implementado en `v0.7.0`)

- **Bóveda de Identidad separada:** desacoplamiento mediante **`patient_token`** opaco y gestión dedicada de llaves en **KMS / Vault**.
- **Marco legal chileno exigible:**
  - **Ley 20.584 / D.S. 41:** reserva de ficha clínica, trazabilidad de accesos y **retención mínima de 15 años**.
  - **Ley 21.719** *(entrada en vigencia prorrogada al **15 de octubre de 2027** por **Ley 21.855**)*: se establece explícitamente que **un dato seudonimizado vinculado a una bóveda sigue siendo dato personal sensible de salud** sujeto a cumplimiento íntegro —a diferencia de Etapa 1, donde no ingresa ningún dato de paciente.
- **Estándares clínicos y de seguridad reforzada:** salvaguardas técnicas **HIPAA** (con **BAA** cuando corresponda por contrato), controles reforzados **OWASP ASVS 5.0**, e interoperabilidad **HL7 FHIR R4 / CL Core / Ley 21.668** vía **Mirth Connect / HAPI FHIR / SMART on FHIR**.

---

> **Declaración explícita de no-certificación (`v0.7.0`):** `Valar v0.7.0` no posee certificación ISO 27001, SOC 2 ni auditoría externa ASVS/HIPAA vigente y no procesa fichas clínicas. Su garantía verificable hoy es arquitectónica: ejecución offline de Etapa 1, `dependencies = []`, rechazo fail-closed de PHI/SaMD/macros, neutralización de fórmulas en `.xlsx`/`.csv`, cuarentena sanitizada y trazabilidad SHA-256 reproducible con firma humana encadenada.
