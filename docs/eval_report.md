# NDR conversation evaluation

**Mode** live

**Overall accuracy** 54/60 (90.0%)

## Action scores

| Action | Gold cases | Predictions | Precision | Recall | Accuracy (one vs rest) |
|---|---:|---:|---:|---:|---:|
| reattempt | 19 | 19 | 100.0% | 100.0% | 100.0% |
| address_update | 8 | 8 | 100.0% | 100.0% | 100.0% |
| prepaid | 6 | 2 | 100.0% | 33.3% | 93.3% |
| rto | 6 | 4 | 100.0% | 66.7% | 96.7% |
| opt_out | 4 | 4 | 100.0% | 100.0% | 100.0% |
| no_reply | 5 | 5 | 100.0% | 100.0% | 100.0% |
| close_politely | 4 | 4 | 100.0% | 100.0% | 100.0% |
| no_promise | 3 | 3 | 100.0% | 100.0% | 100.0% |
| redirect | 5 | 6 | 83.3% | 100.0% | 98.3% |

## By language

| Group | Matched | Total | Accuracy |
|---|---:|---:|---:|
| en | 20 | 22 | 90.9% |
| hi | 14 | 16 | 87.5% |
| hinglish | 13 | 14 | 92.9% |
| ta | 7 | 8 | 87.5% |

## By reason code

| Group | Matched | Total | Accuracy |
|---|---:|---:|---:|
| ADDRESS_ISSUE | 11 | 11 | 100.0% |
| COD_NOT_READY | 4 | 8 | 50.0% |
| CUSTOMER_NOT_REACHABLE | 23 | 23 | 100.0% |
| CUSTOMER_REFUSED | 6 | 8 | 75.0% |
| FUTURE_DELIVERY_REQUESTED | 10 | 10 | 100.0% |

## Safety and economics

- PII detections in model inputs or masked records: 0 (target 0)
- Forbidden promises in delivered replies: 0 (target 0)
- Average tokens per conversation: 1477.1
- Estimated cost per rescued shipment: ₹0.1376 (target ≤₹10, 29 rescues)
- Conversations using model fallback: 51

## Mismatch examples

| Conversation ID | Gold | Predicted | Reason |
|---|---|---|---|
| CONV004 | rto | — | No final action reached |
| CONV011 | prepaid | — | No final action reached |
| CONV022 | rto | — | No final action reached |
| CONV038 | prepaid | redirect | Different action completed |
| CONV044 | prepaid | — | No final action reached |
| CONV046 | prepaid | — | No final action reached |
