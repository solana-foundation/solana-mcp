set shell := ["bash", "-eu", "-o", "pipefail", "-c"]

prod_yml := "prod.yml"

fmt:
    pnpm format
    pnpm lint:fix

test:
    pnpm test

# Needs Java 17+ and ingestion/requirements-test.txt installed.
ingestion-test:
    python3 ingestion/test_ingestion.py -v

# Run the 50-question benchmark against `url`, comparing with prod.
eval url name="mine":
    pnpm dlx tsx eval/run.ts --endpoint prod=https://mcp.solana.com/mcp --endpoint {{name}}={{url}}

# Deploy ingestion job + dashboard via Databricks Asset Bundle. Reads
# gitignored `prod.yml` for variable values (schema, warehouse_id, vs_index,
# ...). The MCP server itself runs on Cloud Run and is deployed automatically
# on push to main via .github/workflows/deploy-cloudrun.yml; the Databricks
# side owns retrieval resources and dashboard wiring.
deploy:
    @if [ ! -f "{{prod_yml}}" ]; then echo "missing {{prod_yml}} at repo root — see databricks.yml for required variables"; exit 1; fi
    @if [ ! -f "dashboards/solana_mcp.lvdash.json" ]; then echo "missing dashboards/solana_mcp.lvdash.json — cp dashboards/solana_mcp.example.lvdash.json dashboards/solana_mcp.lvdash.json and set catalog/schema per dataset"; exit 1; fi
    databricks bundle deploy --target prod

# Validate bundle config without deploying.
bundle-validate:
    databricks bundle validate --target prod
