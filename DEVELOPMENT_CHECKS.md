# On-demand development checks

Property-page button only; no pipeline, page-view, scheduler, Olie or background paid calls. GET reads our saved record. POST reserves a durable request, calls the fixed Viking Atlas parcel-check endpoint once, validates it, then saves geometry, parcel ID, warnings, source attribution and observation date. No derived listing/pricing facts are overwritten.

Saved checks survive weekly listing replacement and reuse the same LINZ parcel when a later listing's location lies inside its saved polygon. Same-point simultaneous viewers share a pending reservation. PostgreSQL serializes budget/reservation writes; a saved pending record survives a worker crash and prevents another charge. Failed/unknown outcomes are retained for admin review, never automatically retried. There is no paid refresh endpoint.

The owner confirmed provider permission for indefinite per-property retention/reuse on19December2026. There is no automatic expiry. No bulk harvesting, model training, rates or optional zoning add-on is requested. Requests include geographic coordinates only, no user names, contact details or API key in the client.

Server variables (API service only):

- VIKING_ATLAS_API_KEY: secret key from the provider.
- VIKING_ATLAS_ENABLED=true: activate only with a plan permitted for the intended customer use. Sandbox is evaluation/prototyping only; public developer terms require Builder or above for commercial integration.
- VIKING_ATLAS_MONTHLY_LIMIT: positive local monthly request cap, e.g.200 for initial evaluation. Includes failed/reserved requests conservatively; provider quota may also have usage outside this application.

Without all three variables, new purchases are disabled. Existing saved checks can still be viewed. Add neither key nor variables to frontend builds. Satellite imagery reuses the application's existing imagery configuration, attribution and licensing.

GeoJSON is drawn over satellite tiles with distinct parcel/water/wastewater/stormwater styles. A parcel at the listing's geocode is not represented as verified unit-title identity; the UI requires title/boundary confirmation. Missing coverage and unknown fields are not interpreted as absence of infrastructure or confirmed capacity. Returned attribution and the required preliminary-planning/beforeUdig warning are visible.

Tests use an isolated database and mocked provider, never real paid requests. New table is additive through metadata bootstrapping and an idempotent Alembic migration; no existing listing, password, billing or collection configuration is changed.
