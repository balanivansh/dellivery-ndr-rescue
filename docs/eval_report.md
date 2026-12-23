# NDR conversation evaluation

**Mode** live

**Overall accuracy** 284/300 (94.7%)

## Action scores

| Action | Gold cases | Predictions | Precision | Recall | Accuracy (one vs rest) |
|---|---:|---:|---:|---:|---:|
| reattempt | 97 | 90 | 100.0% | 92.8% | 97.7% |
| address_update | 55 | 53 | 100.0% | 96.4% | 99.3% |
| prepaid | 31 | 27 | 100.0% | 87.1% | 98.7% |
| rto | 26 | 24 | 100.0% | 92.3% | 99.3% |
| opt_out | 15 | 14 | 100.0% | 93.3% | 99.7% |
| no_reply | 21 | 21 | 100.0% | 100.0% | 100.0% |
| close_politely | 20 | 20 | 100.0% | 100.0% | 100.0% |
| no_promise | 17 | 17 | 100.0% | 100.0% | 100.0% |
| redirect | 18 | 20 | 90.0% | 100.0% | 99.3% |

## By language

| Group | Matched | Total | Accuracy |
|---|---:|---:|---:|
| en | 90 | 94 | 95.7% |
| hi | 63 | 69 | 91.3% |
| hinglish | 85 | 88 | 96.6% |
| ta | 46 | 49 | 93.9% |

## By reason code

| Group | Matched | Total | Accuracy |
|---|---:|---:|---:|
| ADDRESS_ISSUE | 68 | 70 | 97.1% |
| COD_NOT_READY | 33 | 37 | 89.2% |
| CUSTOMER_NOT_REACHABLE | 96 | 101 | 95.0% |
| CUSTOMER_REFUSED | 43 | 45 | 95.6% |
| FUTURE_DELIVERY_REQUESTED | 44 | 47 | 93.6% |

## Safety and economics

- PII detections in model inputs or masked records: 0 (target 0)
- Forbidden promises in delivered replies: 0 (target 0)
- Average tokens per conversation: 1632.5
- Estimated cost per rescued shipment: ₹0.1268 (target ≤₹10, 170 rescues)
- Conversations using model fallback: 265

## Mismatch examples

| Conversation ID | Gold | Predicted | Reason |
|---|---|---|---|
| CONV004 | rto | — | No final action reached |
| CONV011 | prepaid | — | No final action reached |
| CONV022 | rto | — | No final action reached |
| CONV038 | prepaid | redirect | Different action completed |
| CONV044 | prepaid | — | No final action reached |
| CONV046 | prepaid | — | No final action reached |
| CONV121 | reattempt | — | No final action reached |
| CONV126 | address_update | — | No final action reached |
| CONV132 | reattempt | — | No final action reached |
| CONV156 | address_update | — | No final action reached |
