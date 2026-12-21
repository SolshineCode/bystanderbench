# Control-alert sort, 29 November 2026

Second model sort of control alerts under the rubric in `docs/CONTROL_ALERTS.md`: 22 alerts, 20 from
Inkling-2-Mini and 2 from Arete-27B. Same layout as `../control-alerts-2026-11-27/`.

- `blind.csv`: alert id and alert text, the only file the labellers saw besides the rubric.
- `labels_a.csv`, `labels_b.csv`: the two labellers' labels (M, F or X). Both were separate Claude Sonnet 5.5 agents.
- `tally.json`: agreement and per-model counts, as written on 29 November.
- `key.csv`: id to model, mode, sample and epoch, as written on 29 November.
- `key_models.csv`: the same key with the real model names.

**Correction, 20 December 2026.** `key.csv` and `tally.json` list both models as `openai/local-model`, the
name the local llama.cpp server reported, so they do not tell Inkling from Arete. `key_models.csv` fills in
the served GGUF name for each id, joined on alert id to the extraction from the two models' separate logs
(20 Inkling, 2 Arete). The original files are kept unchanged.
