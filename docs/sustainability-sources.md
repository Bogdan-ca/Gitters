# Sustainability data sources for the `/sustainability` endpoint

Consolidated catalog of every live, citable data source covering data-center
**water, carbon, electricity, embodied emissions, e-waste, air quality, and
community impact** — pulled from governments, global agencies, regulators,
NGOs, standards bodies, operator transparency reports and academic
institutions. Output of 26 parallel research agents (May 2026).

Each entry: **Owner · URL · Coverage · Resolution · Fields · Auth ·
License · Cadence · Adapter fit**.

---

## 0. Prioritized integration shortlist

Tier-A picks (zero auth, machine-readable, drop-in for an adapter):

1. **NESO UK Carbon Intensity API** — 30-min gCO₂/kWh GB, 48h forecast, 14 DNO regions. CC-BY 4.0, no key. (already wired)
2. **Energi Data Service (Energinet, DK)** — CKAN REST. Hourly DK1/DK2 mix + CO₂ + DC-sector consumption. CC-BY 4.0. (partially wired)
3. **EirGrid Smart Grid Dashboard** — 15-min CO₂ intensity for ROI/NI/all-island. JSON. Critical because Ireland's DCs = 21% of grid load.
4. **CSO Ireland DCM01 (PxStat JSON-stat 2.0)** — quarterly DC metered electricity %. CC-BY 4.0.
5. **EPA eGRID** — annual gCO₂/kWh per US subregion, XLSX. Public domain.
6. **EIA Open Data API v2** — hourly Form-930 fuel mix + state generation. Free key.
7. **ENTSO-E Transparency Platform** (deeper use) — A75 generation-by-type, A72 reservoir filling, A77/A80 outages, A11 cross-border flows for consumption-based CI.
8. **ERCOT public dashboard JSON** — 5-min Texas fuel mix; only zero-auth source for the Dallas/Austin DC corridor.
9. **OpenNEM** (`api.opennem.org.au`) — pre-computed 5-min carbon intensity per Australian NEM region, CC-BY 4.0.
10. **Fingrid open data API** — 200+ datasets incl. native CO₂ intensity (#265), free key.
11. **Elia Open Data (BE)** — Opendatasoft REST, no auth, mix + measured wind/solar.
12. **REE apidatos (ES)** — peninsula + 4 island systems, hourly mix + CO₂ widget.
13. **RTE éCO2mix (FR)** — 15-min mix and CO₂. Etalab 2.0. (already wired)
14. **Brazil ONS** — CKAN, 30-min SIN generation by source for 4 subsystems.
15. **Colombia XM SIMEM** — modern REST, hourly mix.
16. **Chile Coordinador SEN** — 5-min real-time, high solar variability.
17. **NZ EMI** — 5-min plant-level fuel mix.
18. **Ember Climate** (`ember-energy.org/data`) — global CC-BY country mix monthly + yearly. Ideal for non-OECD fallback.
19. **Climate TRACE** (`api.climatetrace.org/v6`) — asset-level emissions globally, CC-BY 4.0. (already wired)
20. **Electricity Maps** — best single global feed; free tier limited but commercial worth it.
21. **WattTime** — only free MOER (marginal) source for US BAs.
22. **gridStatus.io** — 10K free req/mo across all 7 US ISOs.
23. **WRI Aqueduct v4** — global sub-basin water-stress shapefile/ArcGIS REST. CC-BY 4.0.
24. **AWARE (WULCA)** — LCA-grade scarcity factor per watershed.
25. **JRC EDO + Copernicus CDS ERA5-Land** — drought + soil moisture, EU + global.
26. **USGS NWIS / waterservices** — real-time streamflow + groundwater, JSON, public domain.
27. **US Drought Monitor API** (`usdmdataservices.unl.edu`) — weekly D0–D4 score per county.
28. **USBR RISE** — Western US reservoir levels.
29. **OpenAQ v3** — single global REST for nearby PM2.5/NO₂.
30. **EPA EJScreen REST** — community burden + diesel PM per US block group.
31. **Boavizta API** — open embodied-carbon API for servers/CPUs/GPUs/cloud.
32. **Cloud Carbon Footprint coefficient tables** (GitHub, Apache-2.0) — instance-level cloud embodied.
33. **GoogleCloudPlatform/region-carbon-info** — Apache-2.0 CSV per GCP region (CFE % + grid CI).
34. **Microsoft Datacenter Fact Sheets** — only public per-Azure-region PUE/WUE.
35. **Meta Sustainability Report appendix** — per-site PUE/WUE for ~18 named campuses.
36. **OVHcloud per-region dashboard** — closest to API-grade colo transparency.
37. **Eurostat env_waselee** — EU country IT/server recycling rates.
38. **UN Global E-waste Monitor / SCYCLE portal** — global e-waste kg/capita.
39. **World Bank API** + **UN SDG API** + **UNFCCC DI** — country annual fallback.
40. **NOAA HRRR via AWS Open Data** — 3 km hourly solar + smoke for North America.

Tier-B (signup or scrape but high value): IEA Real-Time Electricity tracker,
WRI Aqueduct Floods, NASA TROPOMI/OCO-2, Copernicus CAMS forecasts, EPA
GHGRP, BAFA EnEfG German DC register (HTML scrape, mandatory per-site PUE),
EU CSRD ESRS XBRL filings via national OAMs / ESAP.

---

## 1. Live grid carbon-intensity / electricity APIs

### 1a. Multi-zone aggregators
| Source | URL | Coverage | Auth | License | Cadence |
|---|---|---|---|---|---|
| Electricity Maps | electricitymaps.com / api.electricitymap.org | ~230 zones | Free key (limited zones) + paid | Proprietary; CC-BY-SA on map | Hourly |
| WattTime | docs.watttime.org | US BAs + expanding | Free Analyst tier; Pro paid | Proprietary | 5 min (MOER) |
| gridStatus.io | docs.gridstatus.io | 7 US ISOs + AESO | Free 10k req/mo | API proprietary; lib BSD-3 | 5 min |
| Singularity Energy | api.singularity.energy/docs | US + select EU | Free key on request | Proprietary | Hourly |
| Ember Live | ember-energy.org/data | 215 countries (live: ~EU/UK/US/AU/IN/BR) | None | CC-BY 4.0 | Hourly/monthly |
| CO₂ Signal | docs.co2signal.com | Global (mirrors EM) | Free signup, 1 req/hr/zone | ODbL | Hourly |
| Carbonara.ai | docs.carbonara.ai | EU + US derived | Free 1k req/day | Proprietary | Hourly + 48h forecast |
| TransitionZero | api.transitionzero.org | Global plant-level | Free for research | CC-BY-NC | Daily-monthly |

### 1b. National / TSO open APIs

**UK / Ireland**
- **NESO Carbon Intensity API** — `api.carbonintensity.org.uk` — GB national + 14 DNO regions, 30 min, +48h forecast. CC-BY 4.0, no auth.
- **NESO Data Portal** — `neso.energy/data-portal` — CKAN; demand, embedded gen, BMRS, FES.
- **EirGrid Smart Grid Dashboard** — `smartgriddashboard.com/DashboardService.svc` — 15-min CO₂, demand, wind, fuel mix, ROI/NI/all-island.
- **CSO Ireland DCM01** — `ws.cso.ie/public/api.restful/PxStat.Data.Cube_API.ReadDataset/DCM01/JSON-stat/2.0/en` — quarterly DC % of metered electricity.
- **CRU Ireland** publications — `cru.ie/publications` — DC connection-policy decisions (CRU/24/070).
- **UK Met Office DataHub / MIDAS** — `data.hub.api.metoffice.gov.uk` — 360 free calls/day; MIDAS Open free.
- **Met Éireann** — `prodapi.metweb.ie` — hourly obs + forecast, CC-BY 4.0.
- **UK EA Hydrology API** — `environment.data.gov.uk/hydrology` — England streamflow, levels, groundwater. OGL.
- **UK CCA register** — `gov.uk/government/publications/climate-change-agreements-register-of-participants` — per-DC-sector efficiency targets.
- **DUKES + ECUK** (DESNZ) — emission factors + sector electricity.
- **techUK Data Centre Climate Reports** — annual sector PUE, kWh/m², water.

**Continental Europe TSOs**
- **ENTSO-E Transparency Platform** — `web-api.tp.entsoe.eu/api` — free token. DocTypes: A44 prices, A75 generation per type, A65 load, A68 capacity, A72 reservoir filling, A11 cross-border flows, A77/A80 outages, A85/A86 imbalance, A69 wind/solar forecast. License CC-BY 4.0. Use python wrapper `entsoe-py`.
- **ENTSOG** — `transparency.entsog.eu/api/v1/` — gas flows; predicts gas-fired generation.
- **Open Power System Data** — `data.open-power-system-data.org` — hourly EU mirror, CSV/SQLite.
- **OpenENTRANCE / SciENTSO-E (JRC)** — scenario + cleaned ENTSO-E historicals.
- **Statnett (NO)** — `driftsdata.statnett.no` — production by source, NO1–NO5 zones, frequency, hydro reservoirs. Open.
- **Svenska kraftnät (SE)** — `mimer.svk.se` JSON; SE1–SE4 mix, balancing.
- **Fingrid (FI)** — `data.fingrid.fi/api/datasets/{id}/data` — CO₂ intensity dataset #265, free `x-api-key`. CC-BY 4.0. **Most mature in Europe.**
- **Energinet (DK)** — `api.energidataservice.dk` — `ElectricityBalanceNonv`, `CO2Emis`, `CO2EmisProg`, `ConsumptionDE35Hour`, `Forecasts_5Min`, `RealtimeMarket`. Open.
- **REE (ES)** — `apidatos.ree.es/{lang}/datos/{cat}/{widget}` — peninsular + Canarias/Baleares/Ceuta/Melilla. Hourly with CO₂.
- **RTE (FR)** — `data.rte-france.com` (OAuth2, free) + `eco2mix.rte-france.com` widgets. Etalab 2.0.
- **Terna (IT)** — `developer.terna.it` (OAuth2) + `dati.terna.it`. CC-BY 4.0. 15 zones.
- **TenneT (NL/DE)** — `tennet.org/api/...` — load + forecast, wind/solar measured + forecast, imbalance.
- **50Hertz / Amprion / TransnetBW** — CSV downloads per German control zone.
- **Elia (BE)** — `opendata.elia.be` (Opendatasoft). 100+ datasets, CC-BY 2.0. Excellent.
- **Swissgrid (CH)** — XLSX/CSV only.
- **PSE (PL)** — `api.raporty.pse.pl/api/{report}` since 2023. JSON.
- **MAVIR (HU)** — `mavir.hu/rtdwweb/webuser/chart/...` — undocumented but stable JSON.
- **ČEPS (CZ)** — JSON behind `ceps.cz/_layouts/15/Ceps/_Pages/GraphData.aspx`.
- **SEPS (SK), ELES (SI), HOPS (HR), IPTO/ADMIE (GR), ESO (BG)** — rely on ENTSO-E.
- **Transelectrica (RO)** — `transelectrica.ro/widget/web/tel/...` JSON widgets.
- **Nord Pool** — legacy public JSON + paid `data.nordpoolgroup.com`.
- **SMARD.de (BNetzA)** — `smard.de/app/chart_data/{filter}/{region}/{filter}_{region}_{resolution}.json` — generation, consumption, residual load, cross-border. Filter codes 1223–1228 generation; 5000 consumption; 22387–22396 cross-border. CC-BY 4.0.

**North America**
- **EPA eGRID** — `epa.gov/egrid/download-data` — 26 US subregions, annual gCO₂e/kWh. Public domain.
- **EIA Open Data API v2** — `api.eia.gov/v2/` — hourly RTO data, monthly Form 923, annual Form 860. Free key.
- **ERCOT** — `ercot.com/api/1/services/read/dashboards/fuel-mix.json` — 5-min Texas mix.
- **BPA** — `transmission.bpa.gov/business/operations/Wind/baltwg.aspx` — 5-min PNW load/wind/hydro.
- **ENERGY STAR Portfolio Manager** — `portfoliomanager.energystar.gov/webservices` — DC PUE/WUE benchmarking, account required.
- **GSA DCOI inventory** — `datacenters.cio.gov` + `itdashboard.gov` CSV.
- **DOE Better Climate Challenge** — `betterbuildingssolutioncenter.energy.gov/challenge/sectors/data-centers`.
- **LBNL US DC Energy Usage Report 2024** — eta-publications.lbl.gov.

**APAC**
- **AEMO NEMWeb / Data Dashboard** — 5-min dispatch + emissions intensity, AEMO open terms.
- **OpenNEM** — `api.opennem.org.au/stats/power/network/NEM` — pre-computed CI per region, CC-BY 4.0.
- **Clean Energy Regulator NGER** — facility-level Scope 1/2 emissions, CSV/XLSX, CC-BY 4.0.
- **NZ EMI** — `api.electricityinfo.co.nz` (free key) + bulk CSV. 5-min plant-level.
- **Transpower NZ** — `transpower.co.nz/system-operator/live-system-and-market-data`.
- **Singapore EMA** — `ema.gov.sg/resources/singapore-energy-statistics` + EMC half-hourly USEP.
- **METI e-Stat (JP)** — `e-stat.go.jp/api/` — DC sector energy disclosures (Energy Conservation Act).
- **OCCTO / regional utilities (TEPCO, Kansai, Chubu, Tohoku, Kyushu, Hokkaido, Hokuriku, Chugoku, Shikoku, Okinawa)** — per-utility hourly area CSV.
- **JEPX** — 30-min spot prices, 9 areas.
- **KPX EPSIS (KR)** — `epsis.kpx.or.kr` — hourly fuel mix, KOGL Type-1.
- **Taiwan TPC** — `data.gov.tw` — 10-min generation mix.
- **POSOCO/Grid-India NLDC + CEA** — daily PDFs/CSVs; CEA CO₂ Baseline Database annual.
- **IMDA (SG)** Green DC Roadmap — SS 564, SS 668 standards.
- **IEMOP (PH)** — WESM 5-min LMP for Luzon/Visayas/Mindanao.
- **Malaysia ST MEIH, Thailand EGAT/ERC, Indonesia ESDM, Vietnam EVN/NLDC, HK CLP/HKE, China NDRC/CAICT** — annual/daily PDFs only.

**LATAM**
- **Brazil ONS** — `dados.ons.org.br` (CKAN), 30-min subsystem mix, CC-BY.
- **CCEE** — `ccee.org.br/web/guest/dados-e-analises/dados-abertos` PLD.
- **ANEEL BIG** — `dadosabertos.aneel.gov.br` — plant registry.
- **CENACE Mexico** — `cenace.gob.mx/SIM/...` — scrape XLS/CSV.
- **Argentina CAMMESA** — `api.cammesa.com/demanda-svc/`.
- **Chile Coordinador Eléctrico Nacional** — `coordinador.cl/operacion/` 5-min SEN.
- **Colombia XM SIMEM** — `simem.co/backend-files/api/` — modern REST, hourly. Best LATAM API.
- **Peru COES SINAC** — `coes.org.pe/Portal/portalinformacion/Generacion`.
- **Costa Rica ICE/CENCE** — `apps.grupoice.com/CenceWeb/CencePosdespacho.jsf`.

**Africa + Middle East**
- **Eskom (ZA)** — `eskom.co.za/dataportal/` — hourly Station Build-Up XLSX (scrape).
- **CSIR Energy Centre dashboard** — annual ZA grid EF.
- **NOGA (IL)** — `noga-iso.co.il` — ~5-min generation by fuel (HTML scrape).
- **EWEC (UAE)** — `ewec.ae` — daily Barakah-inclusive Abu Dhabi mix.
- **DEWA, Masdar, MOEI (UAE)** — annual ESG reports.
- **Egypt EEHC/EETC/NREA, Morocco ONEE/MASEN, Nigeria TCN/NSONG, Kenya EPRA, Ghana EC, Ethiopia EEU, Saudi WERA/SEC, Jordan NEPCO** — annual/daily PDFs only.
- **IRENASTAT** — `api.irena.org/` — only AF+ME region with real REST endpoint. CC-BY 4.0.

---

## 2. Government & regulatory data-center disclosures

**EU**
- **Commission Delegated Regulation (EU) 2024/1364 — EU Data Centre Rating Scheme** — JRC-operated public registry; first reporting Sep 2024 / annual May. Fields: floor area, IT power, traffic, energy in/out, renewables, water, heat reuse, PUE, WUE, ERF, REF, CUE, GHG. Aggregated public; per-site confidential 2 yrs.
- **Germany EnEfG / BAFA register** — `energieeffizienz-rechenzentren.de` — public per-DC PUE/WUE/ERF for ≥300 kW (≥100 kW from 2027). HTML scrape.
- **Ireland CRU + CSO** — DC connection policy CRU/24/070 + CSO DCM01 (PxStat).
- **Denmark Energinet + DEA** — `ens.dk` + Energi Data Service.
- **Netherlands CBS / ACM / DDA** — CBS StatLine OData (table 84672NED) + DDA "State of Dutch Data Centers".
- **France ADEME Base Empreinte** — `base-empreinte.ademe.fr` — emission factors API. RTE éCO2mix on `opendata.reseaux-energies.fr`.
- **EU Code of Conduct for DCs (JRC)** — `e3p.jrc.ec.europa.eu/communities/data-centres-code-conduct` — annual participant + endorser lists (XLSX/PDF). ~500 DCs since 2008.
- **Climate Neutral Data Centre Pact** — `climateneutraldatacentre.net/signatories` — public roster (~80% EU commercial market).
- **Eurostat env_wat_*** — water statistics, NUTS 0/2.
- **Eurostat env_waselee** — IT/telecom (Cat 6.2) recycling rates per EU country.

**EU corporate ESRS / CSRD**
- **EFRAG ESRS XBRL Taxonomy** — `efrag.org/en/sustainability-reporting/esrs-workstreams/esrs-xbrl-taxonomy`.
- **National OAMs** (DE Bundesanzeiger, FR INPI, NL KvK) → **ESAP** (live 2027). FY 2024 reports filed 2025: Equinix EMEA, Digital Realty EU, OVHcloud, Hetzner, Atos, NTT EU. Required: ESRS E1-5 energy by source, E1-6 Scope 1/2/3, E3-4 water from stressed basins.

**US**
- **DOE Better Climate Challenge** + **LBNL 2024 DC Energy Usage Report**.
- **EPA Energy Star Portfolio Manager** + **EPA eGRID** + **EPA WaterSense DC tech doc**.
- **EIA Open Data API v2**.
- **NIST DC metrics** (definitions only).
- **GSA DCOI** — federal facility inventory.
- **Virginia (SCC, DEQ, JLARC), Oregon (DEQ + OWRD), Texas (PUC, TCEQ, ERCOT), Arizona (ACC, DWR), Washington (UTC, BPA, Ecology)** — state-level filings.
- **EPA GHGRP (FLIGHT)** — `ghgdata.epa.gov` — DC backup-gen permits >25k tCO₂e.
- **CEQ EJScreen 2.3** — `ejscreen.epa.gov/mapper/ejscreenRESTbroker.aspx` — block-group EJ score.
- **CEJST** — `screeningtool.geoplatform.gov` — disadvantaged-tract flag.
- **US SEC EDGAR** — `data.sec.gov/` — 10-K voluntary climate disclosures (Alphabet, Microsoft, Amazon, Meta, Apple, Oracle, Equinix, Digital Realty, Iron Mountain).

**APAC regulatory**
- IMDA SS 564 / SS 668 (SG); METI Energy Conservation Act amendments 2023 (JP); China NDRC East Data West Compute PUE caps (≤1.25 tier-1, ≤1.5 west); Taiwan TPC + Climate Change Response Act.

---

## 3. Global agencies

**IEA** (IEA T&Cs — attribution, non-commercial, no bulk redistribution unless paid)
- "Electricity 2024" — DC TWh projections.
- "Energy and AI" 2025 — AI/DC water + carbon coefficients (best public source).
- DC tracking page CSVs at `iea.org/energy-system/buildings/data-centres-and-data-transmission-networks`.
- **Real-Time Electricity Tracker** — hourly, ~50 OECD+major; reverse-engineerable JSON.
- Energy Statistics Data Browser, GHG Emissions from Energy, Power Sector CI, EBC Annex 86 (DC heat reuse).

**UN / ITU / GeSI**
- **ITU-T L.1410** (LCA), **L.1300** (green DC best practices), **L.1330** (energy-efficiency measurement), **L.1470/L.1471** (ICT net-zero).
- **UNITAR/ITU Global E-waste Monitor** — `globalewaste.org` + SCYCLE portal.
- **UN SDG Global Database** — `unstats.un.org/SDGAPI/swagger` (OpenAPI). Indicators 7.2.1, 13.2.2.
- **UNFCCC DI** — `di.unfccc.int/flex_annex1` — Annex I sector 1.A.1.a electricity & heat.
- **UNFCCC NDC Registry** — `unfccc.int/NDCREG`.
- **UNEP Emissions Gap Report**, **WMO GAW / WDCGG**.

**OECD / World Bank**
- **OECD SDMX-JSON** — `sdmx.oecd.org/public/rest/data/{flow}/{key}` — AIR_GHG, ELE_PROD.
- **World Bank API** — `api.worldbank.org/v2/country/{ISO}/indicator/{code}` — EG.ELC.RNEW.ZS, EN.ATM.CO2E.PC, ER.H2O.FWST.ZS. Zero auth, CC-BY 4.0.

**IRENA**
- **IRENASTAT PXWeb** — `pxweb.irena.org/api/v1/` — installed capacity, generation, LCOE.
- **IRENA Renewable Capacity Statistics** annual.

---

## 4. Standards & corporate frameworks

**KPI standards (paywalled spec, free reference)**
- **ISO/IEC 30134-2 PUE, -3 REF, -4 ITEEsv, -5 ITEU, -6 ERF, -8 CER, -9 WUE**.
- **ISO/IEC 22237 / EN 50600** (DC facilities).
- **ISO 14064** (GHG), **ISO 14046** (water footprint).
- **The Green Grid** WP #49 (PUE), #32 (CUE), #35 (WUE) — free PDFs.
- **ETSI EE EN 305 200-3-1** (DCEM), **EN 303 470** (server EE).

**Corporate disclosure & target frameworks**
- **CDP Open Data Portal** — `data.cdp.net` — Socrata, CC-BY (subset). Full corporate paid.
- **CDP Climate + Water Security** disclosures cover all major DC operators.
- **GHG Protocol** Corporate, Scope 2, Scope 3, ICT sector + grid emission factors XLSX.
- **SBTi "Companies Taking Action"** — public Excel/CSV; weekly refresh.
- **SBTi ICT Sector Methodology**.
- **RE100 members list** — `there100.org/re100-members` — annual disclosure CSV.
- **24/7 Carbon-Free Energy Compact** — `gocarbonfree247.com` — signatory list.
- **EnergyTag granular certificates** — pilot deployments (Granular Energy, FlexiDAO, M-RETS, Elia EGC, Spain).
- **TCFD / IFRS S2** mandatory in UK, JP, AU, NZ, BR, SG (2024–2026 phase-in).
- **TNFD** — early adopters (~500).

**Industry self-regulation**
- **EU Code of Conduct for Energy Efficiency in DCs** — JRC E3P, free roster.
- **Climate Neutral Data Centre Pact** — public signatories.
- **Open Compute Project Sustainability** + **iMasons Climate Accord** (Embodied Carbon Disclosure base spec, Oct 2025).
- **SDIA Open Data Hub** — member self-reported KPIs.
- **LEED for DCs / BREEAM In-Use** — USGBC project directory (~1,797 LEED DCs via GBIG).
- **Uptime Institute Global DC Survey 2025** — annual aggregates by region.

---

## 5. Operator transparency (per-site / per-region)

**Hyperscalers**
- **Google Environmental Report** (annual PDF) + **PUE per DC** at `google.com/about/datacenters/efficiency/` (quarterly XLSX) + **24/7 CFE dashboard** (`sustainability.google/reports/24-7-by-2030/`) + per-site water in Environmental Report appendix.
- **GoogleCloudPlatform/region-carbon-info** (GitHub, Apache-2.0) — CSV per GCP region: `gco2_kwh_grid`, `cfe_score`, low-CO₂ flag.
- **Microsoft Datacenter Fact Sheets** — `datacenters.microsoft.com/globe/fact-sheets/` — per-Azure-region PUE/WUE/CFE%/water source.
- **Microsoft Environmental Sustainability Report** + **Cloud for Sustainability** + **Emissions Impact Dashboard** (Power BI, customer-bound).
- **microsoft/CarbonAwareSDK** (GitHub) — MIT, mirrors GreenShift's adapter pattern.
- **AWS Customer Carbon Footprint Tool** (CCFT) — customer-only API, monthly mtCO₂e per service.
- **Amazon Sustainability Data Initiative (ASDI)** — free S3 buckets for ERA5, GFS, NEX-GDDP-CMIP6, Sentinel-2, GOES.
- **Amazon Annual Sustainability Report** + ESG datasheet XLSX.
- **Meta Sustainability Report** + **Data Center page** — per-site PUE, WUE, water restoration for ~18 named campuses.
- **Apple Environmental Progress Report** + Supplier Clean Energy Annual Report.
- **Oracle Corporate Citizenship Report** + Cloud Regions Sustainability page.
- **IBM Impact Report** + IBM Cloud DC sustainability subsection.

**Colocation / retail**
- **Equinix Sustainability Report** + ESG datasheet XLSX (per-IBX PUE rollups).
- **Digital Realty / Interxion ESG Report** + per-site PUE/WUE for ~300 sites.
- **NTT Global DC Sustainability** + Japan integrated report (FY March).
- **Iron Mountain** Green Power Pass + CSR report.
- **CyrusOne, CoreSite/American Tower, QTS, EdgeConneX, Aligned, Stack Infrastructure, Colt DCS** — ESG PDFs (varying detail).
- **OVHcloud per-DC dashboard** (`corporate.ovhcloud.com/en/sustainability/`) — quarterly, structured tables. **Best machine-readable colo source.**
- **Hetzner, Scaleway** — per-site PUE/WUE in environmental reports.
- **Telehouse (KDDI), Telstra, Vantage, Compass, AirTrunk, GDS Holdings, VNET, Yotta, CtrlS, Reliance Jio, Bharti** — varying PDF reports.
- **Khazna, G42, stc Cloud, eHosting Etisalat** (ME) — corporate ESG sections.

---

## 6. Water & environmental risk

**Global**
- **WRI Aqueduct v4** — `services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services` + shapefile/GeoTIFF/CSV. ~50k sub-basins (HydroBASINS lvl 6). BWS, BWD, depletion, seasonal variability, W12 composite. CC-BY 4.0.
- **WRI Aqueduct Floods** — `wri-projects.s3.amazonaws.com/AqueductFloodTool/`.
- **WaterGAP** — PANGAEA NetCDF, sectoral withdrawal/consumption 0.5°/monthly 1901-2019.
- **FAO AQUASTAT** — `data.apps.fao.org/aquastat/` — country withdrawal + SDG 6.4.2.
- **NASA GRACE-FO** — PO.DAAC NetCDF — terrestrial water storage anomaly, 300 km monthly.
- **HydroBASINS / HydroATLAS** — `hydrosheds.org` — basin polygons + 56 attributes.
- **WULCA AWARE v1.2c** — LCA scarcity factor per watershed, monthly + annual.
- **UN-Water SDG 6 Data Portal** — `sdg6data.org/api/v1`.
- **World Bank ER.H2O.* indicators** — country annual.
- **Water Footprint Network WaterStat** — sector water footprint.
- **CEO Water Mandate Disclosure Tools** — corporate framework.
- **ESA CCI** soil moisture / lakes / river discharge — CEDA archive.

**US**
- **USGS NWIS** — `waterservices.usgs.gov/nwis/` — 1.9M sites, 15-min streamflow + groundwater. Public domain.
- **USGS Water Use** — county-level, 5-yr cadence.
- **US Drought Monitor** — `usdmdataservices.unl.edu/api`.
- **NOAA NIDIS / drought.gov** — `drought.gov/api`.
- **NOAA CPC** drought outlooks 6–10 / 8–14 day.
- **EPA Water Quality Portal** — `waterqualitydata.us/data`.
- **EPA SDWIS** + **EPA TRI water releases** — Envirofacts `data.epa.gov/efservice/`.
- **NRCS SNOTEL** — `wcc.sc.egov.usda.gov/awdbRestApi/` — Western US SWE.
- **USBR RISE** — `data.usbr.gov/rise/api` — 17 western reservoirs (Hoover, Glen Canyon, Shasta).
- State permits: **VA DEQ CEDS, OR OWRD, AZ DWR ArcGIS, TX TWDB, WA Ecology**.
- **Loudoun Water FOIA permits** + Prineville/Quincy/Dalles disclosures.

**EU**
- **EEA WISE** — `discomap.eea.europa.eu/arcgis/rest/services/` — basin status, abstraction. CC-BY EEA.
- **WFD Reporting Database** — 6-yr cycles.
- **Copernicus CLMS Water & Wetness** — `land.copernicus.eu/api/` — 10 m water bodies, 1 km SWI.
- **Copernicus CDS ERA5-Land** — `cdsapi` Python — soil moisture, ET, runoff, hourly.
- **Copernicus EMS Drought** — `drought.emergency.copernicus.eu/`.
- **JRC EDO** — `edo.jrc.ec.europa.eu/edov2/php/index.php` — CDI, SPI, soil moisture anomaly, weekly.
- **JRC GDO** — global mirror of EDO.
- **Eurostat env_wat_***
- **UK EA Hydrology, SEPA, EPA Ireland HydroNet, RIVM Waterinfo, Pegelonline (DE), Hub'Eau (FR)** — national REST APIs, free.
- River basin authorities: ICPR Rhine, ICPDR Danube, AdB Po, CHE/CHG SAIH, Loire-Bretagne.

---

## 7. Embodied carbon, hardware lifecycle, e-waste

**Live APIs / libraries**
- **Boavizta API** — `api.boavizta.org/docs` — gwp/adp/pe per server/CPU/GPU/cloud SKU. AGPL-3.0 code, CC-BY-SA data. Free. **Best embodied source.**
- **Cloud Carbon Footprint** — `github.com/cloud-carbon-footprint/cloud-carbon-footprint` — Apache-2.0, JSON coefficient tables for AWS/Azure/GCP per-instance.
- **Climatiq** — `api.climatiq.io` — 80k+ factors (DEFRA, EPA, ADEME, exiobase, ecoinvent). Free 200 req/mo.
- **Green Software Foundation SCI** + **Impact Framework** — methodology + YAML manifest. ISO/IEC 21031:2024.
- **Carbon Aware SDK** — github.com/Green-Software-Foundation/carbon-aware-sdk — MIT.
- **co2.js (Green Web Foundation)** — npm, web byte transfer + Green Web Dataset.

**Vendor PCFs (PDFs, public)**
- Dell PowerEdge ~150 SKUs; HPE ProLiant/Apollo/Cray; Lenovo ThinkSystem; Supermicro; Cisco Catalyst/Nexus; Ericsson + Nokia RAN.
- **NVIDIA Sustainability Report** (aggregate Scope 3; per-SKU H100/B100 not disclosed — use Boavizta proxies).
- **Intel CSR + ECO platform**, **AMD Corporate Responsibility**.

**Reference factor sets**
- **ADEME Base Empreinte** — `base-empreinte.ademe.fr` — Etalab 2.0.
- **DEFRA UK GHG Conversion Factors** — annual XLSX, OGL v3.
- **US EPA Emission Factors Hub**.
- **IPCC AR6 WG3 Annex III** — sector LCA, GWP100.
- **Ecoinvent v3.10** — paywalled, accessible via Climatiq passthrough.

**E-waste / circularity**
- **UN Global E-waste Monitor** — `globalewaste.org` + UNITAR SCYCLE.
- **Basel Convention** national reports — `basel.int/Countries/NationalReporting`.
- **Eurostat env_waselee** — JSON-stat, EU IT/server (Cat 6.2) recycling.
- **EU Ecodesign Servers (Reg 2019/424) + EPREL** — `eprel.ec.europa.eu` REST.
- **ENERGY STAR Servers Product Finder** — CSV.
- **EPA SMM Electronics**.
- **R2 / e-Stewards** certified recycler directories.
- **Eurostat env_ac_mfa** — material flows.
- **USGS Mineral Commodity Summaries** — Au/Cu/Co/REE recycling.
- **Microsoft Circular Centers, Google reuse, Meta server reuse, AWS decommissioning** — annual reports.
- **Right to Repair Europe** scorecards.
- **OECD Environment Statistics** — SDMX waste/materials.
- **Sims Lifecycle / Iron Mountain ITAD** whitepapers — avoided-emissions factors.
- **Circle Economy Circularity Gap Report** — global circularity index.

---

## 8. Climate / atmospheric

**NASA**
- **POWER** — `power.larc.nasa.gov/api/temporal/{hourly|daily|climatology}/point` — 0.5°×0.625° hourly 1981–. T2M, RH2M, WS, ALLSKY_SFC_SW_DWN, PRECTOTCORR, GWETROOT, EVPTRNS, CDD/HDD. (already wired)
- **GIBS / Worldview** WMTS — fires (FIRMS), MODIS aerosol, VIIRS night-lights.
- **MERRA-2** — GES DISC OPeNDAP — aerosols, PM2.5 components, T/Q/U/V profiles. Earthdata Login.
- **OCO-2 / OCO-3** — XCO₂ column, SIF.
- **TROPOMI methane (Sentinel-5P)** — CH₄, NO₂, SO₂, CO, HCHO, O₃ daily.
- **AppEEARS** — point/area sampling of MODIS/VIIRS/Landsat/SMAP.
- **Earthdata CMR** — dataset discovery.

**Copernicus**
- **CDS** (`cds.climate.copernicus.eu`) — ERA5, ERA5-Land, S2S, CMIP6. Free key.
- **CAMS** (`ads.atmosphere.copernicus.eu`) — PM2.5/10, NO₂, O₃, SO₂, CO, dust, smoke, GHG forecasts 0–120h.
- **CMEMS** — sea-surface temp for coastal DC cooling.
- **CLMS** — land cover, LST, NDVI, soil moisture, snow.

**ESA / JAXA**
- **ESA CCI** — 26 ECVs via CEDA archive.
- **JAXA GOSAT / GOSAT-2** — XCO₂/XCH₄/XN₂O.
- **GHGSat** — commercial, 25 m methane plumes.

**NOAA**
- **NCEI CDO** — `ncei.noaa.gov/cdo-web/api/v2/` (free token).
- **GFS** — `nomads.ncep.noaa.gov/pub/data/nccf/com/gfs/prod/` — 0.25°, 16-day.
- **HRRR / RAP** via AWS Open Data `s3://noaa-hrrr-bdp-pds/` — 3 km hourly, North America.
- **OISST v2.1**.
- **NIDIS / drought.gov / CPC** (also covered in §6).

**Other**
- **WMO WWIS** — `worldweather.wmo.int/en/json/` — city-level.
- **Open-Meteo** — `archive-api.open-meteo.com/v1/era5` — free ERA5 mirror, no auth, CC-BY 4.0. (already wired)

---

## 9. Air quality & community impact

- **OpenAQ v3** — `api.openaq.org/v3/` — global aggregator, CC-BY 4.0, free key.
- **EPA AirNow** — `docs.airnowapi.org/` — US hourly AQI.
- **EPA AQS** — `aqs.epa.gov/data/api` — historical US criteria pollutants.
- **EEA AQ Index** — `airquality.discomap.eea.europa.eu/`.
- **IQAir AirVisual** — `api.airvisual.com/v2/` — 10k free calls/mo.
- **PurpleAir** — `api.purpleair.com/` — community PM2.5, 2-min.
- **NASA TEMPO** — North America hourly NO₂, HCHO, O₃ (Earthdata).
- **Copernicus CAMS** — see §8.
- **NOAA HeatRisk** — 2.5 km daily 7-day.
- **NOAA CPC Excessive Heat Outlook** — 6–10 / 8–14 day.
- **ECMWF ERA5 WBGT** via CDS.
- **Berkeley Earth** — long-record climate anomaly (CC-BY-NC).
- **EPA EJScreen 2.3** — `ejscreen.epa.gov/mapper/ejscreenRESTbroker.aspx`.
- **CEQ CEJST** — `screeningtool.geoplatform.gov`.
- **EPA RSEI** — toxicity-weighted concentration grid.
- **WHO Global Air Quality Database** — city-level annual.
- **EPA GHGRP (FLIGHT)** — `ghgdata.epa.gov/ghgp/service/`.
- **State Title V air permits** — VA DEQ, OR DEQ, AZ ADEQ, TX TCEQ.

---

## 10. Open emissions & power-system datasets

- **Climate TRACE** — `api.climatetrace.org/v6` — asset-level CO₂/CH₄/N₂O, CC-BY 4.0. (already wired)
- **Open Power System Data** — `data.open-power-system-data.org` — EU hourly mirror.
- **Ember Climate** — `ember-energy.org/data` + GitHub `ember-climate/data` — global monthly + yearly.
- **Global Energy Monitor trackers** — Coal, Gas/Oil, Solar, Wind, Bio, Nuclear, Hydro, Geothermal, Steel — XLSX with lat/lon.
- **WRI Global Power Plant Database** — single CSV, ~35k plants.
- **Our World in Data** — `github.com/owid/co2-data` + `owid/energy-data`.
- **PRIMAP-hist** — Zenodo CSV, 1750–2022 GHG by IPCC sector.
- **EDGAR (JRC)** — gridded 0.1° GHG, 1970–2023.
- **Global Carbon Project / Global Carbon Atlas** — annual budget.
- **TransitionZero TZ Open Data** — REST + bulk, free key.
- **Open Climate Fix** — HuggingFace `openclimatefix/*`, GB solar nowcast.
- **CarbonPlan** — `carbonplan.org/data` — offsets registry, CDR.

---

## How to plug into the existing adapter contract

Each source maps to one or more fields on `CandidateSlot` in
`api/contracts.py`. Suggested adapter additions, mirroring the pattern in
`api/adapters/energinet.py` / `climate_trace.py` / `nasa_power.py`:

```
api/adapters/
  carbon_intensity_global.py      # Electricity Maps + CO2 Signal fallback
  watttime.py                     # MOER for US BAs
  gridstatus.py                   # 7 US ISOs
  ember_live.py                   # global country fallback
  fingrid.py                      # FI grid + native CO2 dataset 265
  elia.py                         # BE Opendatasoft
  opennem.py                      # AU NEM regions
  brazil_ons.py                   # CKAN
  xm_simem.py                     # CO
  chile_coordinador.py            # CL SEN
  nz_emi.py                       # NZ
  irena_stat.py                   # IRENASTAT PXWeb
  worldbank.py                    # country fallback
  unfccc_di.py                    # Annex I baseline EFs
  bafa_enefg_register.py          # German DC PUE/WUE scrape
  cso_dcm01.py                    # Ireland DC %
  google_region_carbon.py         # GitHub CSV
  microsoft_factsheets.py         # PDF parse → JSON cache
  meta_sustainability.py          # report appendix → JSON cache
  ovhcloud_dashboard.py           # quarterly per-region
  equinix_esg.py                  # ESG datasheet XLSX
  digital_realty_esg.py           # ESG datasheet XLSX
  wri_aqueduct.py                 # ArcGIS REST per lat/lon
  wulca_aware.py                  # local GeoTIFF lookup
  jrc_edo.py                      # EU drought
  copernicus_era5_land.py         # cdsapi
  usgs_nwis.py                    # streamflow per lat/lon
  us_drought_monitor.py
  usbr_rise.py                    # Western US reservoirs
  openaq.py                       # nearest-station PM2.5
  ejscreen.py                     # US block-group EJ
  boavizta.py                     # embodied per SKU
  cloud_carbon_footprint.py       # bundled JSON coefficients
  ghg_protocol_factors.py         # static fallback EFs
  sbti_targets.py                 # operator badge
  re100_members.py                # operator badge
  cdp_open_data.py                # corporate baseline
  global_energy_monitor.py        # nearby plants
  un_ewaste_monitor.py            # country e-waste
  eurostat_waselee.py             # EU IT recycling
  noaa_hrrr.py                    # NA solar/smoke forecast
```

The endpoint should expose, per region:

- `grid_intensity_g_per_kwh` (live, marginal where possible) — §1
- `renewable_share_pct`, `low_carbon_share_pct` — §1, §3
- `grid_intensity_forecast_24h` — §1
- `pue`, `wue`, `cue`, `ref`, `erf` per operator/site — §5, §2
- `water_stress_index` (Aqueduct W12) — §6
- `aware_factor` — §6
- `drought_status` — §6
- `nearby_streamflow_anomaly` — §6
- `air_quality_pm25`, `air_quality_no2` — §9
- `community_burden_index` (US-only via EJScreen) — §9
- `e_waste_recycling_pct` — §7
- `embodied_kgco2e_per_server` — §7
- `operator_targets` (SBTi, RE100, 24/7 CFE, CNDCP) — §4
- `regulatory_disclosures` (EU 2024/1364, EnEfG, IFRS S2) — §2
- `methodology` references (ISO 30134-2/-9, ITU L.1300/L.1410, GHG Protocol
  Scope 2, GSF SCI) — §4

License-attribution string for the response payload should cite each upstream
source actually used, per CC-BY / Etalab / OGL / Copernicus / IEA terms.
