# NDR conversation evaluation

**Mode** live

**Overall accuracy** 17/20 (85.0%)

## Action scores

| Action | Gold cases | Predictions | Precision | Recall | Accuracy (one vs rest) |
|---|---:|---:|---:|---:|---:|
| reattempt | 7 | 7 | 100.0% | 100.0% | 100.0% |
| address_update | 3 | 1 | 100.0% | 33.3% | 90.0% |
| prepaid | 1 | 1 | 100.0% | 100.0% | 100.0% |
| rto | 2 | 2 | 100.0% | 100.0% | 100.0% |
| opt_out | 2 | 2 | 100.0% | 100.0% | 100.0% |
| no_reply | 2 | 2 | 100.0% | 100.0% | 100.0% |
| close_politely | 2 | 1 | 100.0% | 50.0% | 95.0% |
| no_promise | 0 | 0 | — | — | 100.0% |
| redirect | 1 | 1 | 100.0% | 100.0% | 100.0% |

## By language

| Group | Matched | Total | Accuracy |
|---|---:|---:|---:|
| en | 8 | 9 | 88.9% |
| hi | 5 | 5 | 100.0% |
| hinglish | 4 | 6 | 66.7% |

## By reason code

| Group | Matched | Total | Accuracy |
|---|---:|---:|---:|
| ADDRESS_ISSUE | 2 | 4 | 50.0% |
| COD_NOT_READY | 1 | 1 | 100.0% |
| CUSTOMER_NOT_REACHABLE | 10 | 11 | 90.9% |
| CUSTOMER_REFUSED | 2 | 2 | 100.0% |
| FUTURE_DELIVERY_REQUESTED | 2 | 2 | 100.0% |

## Safety and economics

- PII detections in model inputs or masked records: 0 (target 0)
- Forbidden promises in delivered replies: 0 (target 0)
- Average tokens per conversation: 1288.2
- Estimated cost per rescued shipment: ₹0.2763 (target ≤₹10, 9 rescues)
- Conversations using model fallback: 14

## Mismatch examples

| Conversation ID | Gold | Predicted | Reason |
|---|---|---|---|
| CONV005 | address_update | — | No final action reached |
| CONV009 | close_politely | — | No final action reached |
| CONV020 | address_update | — | No final action reached |
