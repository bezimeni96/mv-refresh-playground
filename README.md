# MV Refresh Playground

Self-service pipeline za ručno osvežavanje PostgreSQL materialized view-ova (i njihovih zavisnosti) preko **GitHub Actions** UI-ja — bez deljenja DB kredencijala sa developerima/testerima.

Ovaj repo je **playground**: podrazumevano radi u **mock** režimu (simulira `REFRESH` sa delay-em, bez prave baze).

## Kako izgleda tok

1. U GitHubu: **Actions → Refresh Materialized View → Run workflow**
2. Iz dropdown-a izabereš `target_mv` (npr. `mv_reporting_dashboard`)
3. Ostaviš `mock_mode = true` za playground
4. Job rešava DAG zavisnosti, ispisuje plan, pa “osvežava” view-ove redom (sa delay-em)

```
mv_dim_date ──┐
              ├──► mv_fact_orders ──┬──► mv_agg_daily_sales ──┐
mv_dim_customer ┘                   │                         ├──► mv_reporting_dashboard
                                    └──► mv_agg_customer_ltv ─┘
mv_dim_product ──► mv_fact_order_items ──► (isto u daily_sales)
```

## Lokalno (mock)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Osveži ceo reporting lanac (simulacija ~10–15s delay)
python scripts/refresh_mv.py --target mv_reporting_dashboard --mock

# Samo dimenzija
python scripts/refresh_mv.py --target mv_dim_date --mock -v
```

Ili preko env:

```bash
TARGET_MV=mv_agg_daily_sales MOCK_MODE=true python scripts/refresh_mv.py
```

## Stranica (search + toggle)

GitHubov **Run workflow** dijalog ostaje običan select i checkbox. Lokalna stranica ima pretragu po view-ovima i toggle za mock, i šalje isti `workflow_dispatch` na postojeći job.

```bash
python scripts/dispatch_server.py
```

Otvori http://127.0.0.1:8765. Lista dolazi iz [`mv_dependencies.yaml`](mv_dependencies.yaml). Pokretanje ide preko `gh` (ako si ulogovan) ili `GITHUB_TOKEN` / `GH_TOKEN` sa pravom `actions:write`. DB kredencijali i dalje žive samo na Actions jobu.

## GitHub Actions

Workflow: [`.github/workflows/refresh-mv.yml`](.github/workflows/refresh-mv.yml)

| Input | Opis |
| --- | --- |
| `target_mv` | Dropdown svih dozvoljenih MV-ova |
| `mock_mode` | `true` = simulacija sa delay-em (default); `false` = pravi Postgres |

`concurrency.group: mv-refresh` sprečava paralelno sudaranje dva refresh-a.

### CI/CD secrets (samo za live DB, `mock_mode=false`)

U **Settings → Secrets and variables → Actions** podesi:

| Secret | Napomena |
| --- | --- |
| `DB_HOST` | Host Postgres instance |
| `DB_PORT` | Opciono (default u kodu: `5432`) |
| `DB_NAME` | Ime baze |
| `DB_USER` | Nalog sa pravom na `REFRESH MATERIALIZED VIEW` |
| `DB_PASSWORD` | **Uvek kao secret** (ekvivalent GitLab Masked) |

Na GitHubu secrets su uvek enkriptovani i nisu vidljivi u logovima ako ih ne `echo`-uješ. Za production grane koristi environment protection rules (ekvivalent Protected).

## Dodavanje novog materialized view-a

1. Upiši ga u [`mv_dependencies.yaml`](mv_dependencies.yaml):

   ```yaml
   views:
     mv_new_thing:
       depends_on:
         - mv_fact_orders
       concurrently: true   # true samo ako MV ima unique indeks
       mock_delay_seconds: 1.5
   ```

2. Dodaj isto ime u `options:` listu u `.github/workflows/refresh-mv.yml` (GitHub dropdown). Stranica čita YAML i ne traži ovaj korak.
3. Commit / push — novi view se pojavljuje u GitHub UI-ju.

Skripta **odbija** bilo koji `TARGET_MV` koji nije u YAML allowlist-i (zaštita od SQL injection-a).

## Fajlovi

| Fajl | Uloga |
| --- | --- |
| `mv_dependencies.yaml` | Allowlist + zavisnosti + `concurrently` + mock delay |
| `scripts/refresh_mv.py` | DAG / topološko sortiranje, cycle detection, mock ili live refresh |
| `scripts/dispatch_server.py` | Lokalna stranica: search, toggle, `workflow_dispatch` |
| `web/index.html` | Forma te stranice |
| `.github/workflows/refresh-mv.yml` | Manual job + dropdown + concurrency |
| `requirements.txt` | `PyYAML`, `psycopg2-binary` |

## Kasnije (GitLab)

Isti Python + YAML se mogu uključiti u GitLab sa `when: manual`, `options:` za `TARGET_MV` i `resource_group: mv-refresh`. Ovaj playground namerno koristi GitHub Actions.
