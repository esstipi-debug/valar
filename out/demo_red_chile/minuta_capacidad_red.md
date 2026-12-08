# Minuta de Capacidad Intra-Hospitalaria y Red Regional (Nivel 1 Solo Lectura)

**Conservación:** `|Δ| = 0` · **Hospitales 2026:** `47` · **Cero PHI / Firma Humana Requerida**

## 1. Bloqueo Interno (UCI <-> UTI <-> Cuidados Medios)
- El Top 6 de 28 áreas concentra **`83.68%`** de los días-cama saturados (`>=85%`).
- Acoplamiento: `P(UTI>=85% | Medios>=85%) = 89.11%` · `P(UCI>=85% | UTI>=85%) = 76.84%`.
- Hospitales RM con **Candado Dual (UCI+UTI >=85%)** en `2026-10`: **`13`**.

## 2. Red Regional & Integridad
- UCI Adulto RM (`2026-10`): `92.60%`, `14` `>=85%` vs. `1` `<75%` (`1` borrador(es) TTL 900s).
- Valparaíso-SA (`2026-10`): `97.65%` (`p_wait=0.8633`).
- Silencios `STALE_NODE` en UCI Ped. RM: `1` | Bajas `ANOMALY_DROP`: `17`.
