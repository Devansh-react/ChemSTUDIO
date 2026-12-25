# Phase 2 Full Golden Dataset Evaluation Report

Generated: 2026-12-24T10:51:59.244458+00:00
Endpoint: http://127.0.0.1:8000
Dataset: D:\Chem_Procress_studio\tests\golden_dataset\reactions.json (15 entries)

## Pre-flight
- GET /health: True
- Forward model: {'id': 'reactiont5v2-forward', 'object': 'model', 'created': 0, 'owned_by': 'reactiont5v2', 'loaded': True}

## Dataset Statistics
- Total entries: 15
- Evaluated (success): 15
- Failed: 0
- Skipped: 0

## Overall Metrics
- Top-1 exact product accuracy: 0.0667
- Top-1 canonical SMILES accuracy: 0.7333
- Top-3 canonical accuracy: 0.8
- Top-5 canonical accuracy: 0.8667
- Correct selection rate: 0.7333
- Chemical validity rate: 0.8533
- Invalid candidate rate: 0.1467
- Duplicate candidate rate: 0.1067
- No-valid-candidate failure rate: 0.0

## Candidate Totals
- Total candidates generated: 75
- Chemically valid: 64
- Invalid: 11
- Duplicates: 8

## Inference Speed (ms)
- Count: 15
- Average: 9760.5
- Median: 9416.4
- Maximum: 16100.9
- Minimum: 6914.0

## Reaction-Type Breakdown
| Type | Count | Top-1 Canonical | Correct Selection | No-Valid |
|------|-------|-----------------|-------------------|----------|
| C8 aromatic nucleophilic substitution (SNAr) | 4 | 1.0 | 1.0 | 0 |
| C8 bromination (electrophilic aromatic substitution) | 1 | 0.0 | 0.0 | 0 |
| Intramolecular aromatic nucleophilic substitution (cyclization) | 1 | 1.0 | 1.0 | 0 |
| Keto-enol tautomerization | 1 | 0.0 | 0.0 | 0 |
| N1-alkylation (SN2) | 2 | 1.0 | 1.0 | 0 |
| N7-alkylation (SN2) | 6 | 0.6667 | 0.6667 | 0 |

## Failure Analysis
- Correct product absent from all candidates: 2
- Correct product present but not selected: 2
- Selected not canonical match: 4
- Duplicate instances: 8

### Correct product absent (sample)
- RXN_003 (C8 bromination (electrophilic aromatic substitution)): expected Cn1c(=O)c2[nH]c(Br)nc2n(C)c1=O, selected Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O, candidates=5
- RXN_015 (Keto-enol tautomerization): expected Cn1c(=O)c2c(nc3n2CC=C(O)N3c2ccc(S(N)(=O)=O)cc2)n(C)c1=O, selected Cn1c(=O)c2[nH]c(=O)n(-c3ccc(S(N)(=O)=O)cc3)c2n(C)c1=O, candidates=5

### Correct product present but not selected (sample)
- RXN_006 (N7-alkylation (SN2)): expected Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O, selected Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc3ccccc23)n(C)c1=O (rank 1), correct at rank 4
- RXN_013 (N7-alkylation (SN2)): expected Cn1c(=O)c2c(nc(Br)n2CCC(=O)Nc2ccc(S(N)(=O)=O)cc2)n(C)c1=O, selected Cn1c(=O)c2[nH]c(C3CC3)nc2n(C)c1=O (rank 1), correct at rank 3

### Duplicate examples (sample)
- RXN_005: rank 4 'CC(C(=O)Nc1ccc(S(=O)(=O)Nc2ncccn2)cc1)N1C(=O)c2c(ncn2C)N(C)C1=O' -> canonical CC(C(=O)Nc1ccc(S(=O)(=O)Nc2ncccn2)cc1)n1c(=O)c2c(ncn2C)n(C)c1=O (dup of rank 2)
- RXN_006: rank 5 'Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O' -> canonical Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O (dup of rank 4)
- RXN_007: rank 3 'CN1C(=O)c2c(nc(Br)n2CC(=O)Nc2ccc(F)cc2)N(C)C1=O' -> canonical Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccc(F)cc2)n(C)c1=O (dup of rank 1)
- RXN_009: rank 3 'Cn1c(=O)c2c(nc(Nc4ccccc4)n2CC(=O)Nc2ccc(F)cc2)n(C)c1=O' -> canonical Cn1c(=O)c2c(nc(Nc3ccccc3)n2CC(=O)Nc2ccc(F)cc2)n(C)c1=O (dup of rank 1)
- RXN_009: rank 4 'Cn1c(=O)c2c(/nc(Nc3ccccc3)n2CC(=O)Nc2ccc(F)cc2)n(C)c1=O' -> canonical Cn1c(=O)c2c(nc(Nc3ccccc3)n2CC(=O)Nc2ccc(F)cc2)n(C)c1=O (dup of rank 1)
- RXN_011: rank 3 'CN1C(=O)c2c(nc(Nc3ccccc3)n2CCNC(=O)c2ccccc2)N(C)C1=O' -> canonical Cn1c(=O)c2c(nc(Nc3ccccc3)n2CCNC(=O)c2ccccc2)n(C)c1=O (dup of rank 1)
- RXN_011: rank 4 'CN1C(=O)c2c(nc(Nc3ccccc3)n2CCNC(=O)c2ccccc2)n(C)c1=O' -> canonical Cn1c(=O)c2c(nc(Nc3ccccc3)n2CCNC(=O)c2ccccc2)n(C)c1=O (dup of rank 1)
- RXN_012: rank 5 'Cn1c(=O)c2c(nc(Nc4ccc(F)cc4)n2CCNC(=O)c2ccccc2)n(C)c1=O' -> canonical Cn1c(=O)c2c(nc(Nc3ccc(F)cc3)n2CCNC(=O)c2ccccc2)n(C)c1=O (dup of rank 1)

## Comparison with Previous Five-Reaction Test
- Previous test (RXN_001-RXN_005): 4/5 canonical match, no invalid/dup failures naturally.
- Full dataset: 0.7333 top-1 canonical accuracy, 0.1467 invalid rate, 0.1067 duplicate rate.

## Final Assessment
- The model is reachable and returns candidates for every reaction.
- Phase 2 candidate validation correctly retains invalid/duplicate candidates in audit metadata and never selects them.
- Raw model scores are beam scores (not confidence); confidence remains null.

Machine-readable results: D:\Chem_Procress_studio\test-results\phase2_full_golden_evaluation\full_golden_evaluation.json