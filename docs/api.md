# Drop-box API

The drop box stages and prepares one FLAC album at a time. A successful preparation reports validated metadata, and the container wipes the staged audio before reporting its result. The same API serves the browser and scripts.

## Authentication

- Scripts send `CF-Access-Client-Id` and `CF-Access-Client-Secret` over HTTPS to the drop-box origin on each request. The hostname's Access application needs a Service Auth policy for that token. Cloudflare supplies the signed `Cf-Access-Jwt-Assertion` with an empty `sub` and a `common_name` containing the service token Client ID. A verified service identity can make requests without `Origin` when the request has no `CF_Authorization` cookie. Keep the client secret in your script's secret store or environment.
- Browsers sign in through the owner Access policy. Cloudflare supplies the signed application assertion with the user's `sub`. Upload, prepare, cancel, and explicit container wake require an `Origin` that exactly matches the drop-box origin. That check also applies to service-token requests that carry `CF_Authorization` or send an `Origin` header.
- The Worker verifies the assertion signature, issuer, application audience, expiration, and issued-at time. It associates each batch with the verified identity that created it. Access can reject a request at the edge before it reaches the Worker. Those responses can be HTML or redirects.

Cloudflare documents the assertion fields and Service Auth policy setup in its application token and service token references. [Application token](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/application-token/) · [Service tokens](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/)

## Endpoints

| Method and path | Success | Behavior |
| --- | --- | --- |
| `GET /api/info` | `200` JSON | Returns `status: "ok"`, `apiVersion`, `mode`, `limits`, and `prepareFormats`. Served by the Worker without contacting the container. |
| `GET /api/info?wake=1` | `200` JSON | Starts the container if needed and adds `container: "ready"` to the capabilities response once the port responds. |
| `PUT /api/batches/{batch}/tracks/{index}` | `200` JSON | Accepts one binary chunk. Returns `{"received": N}` with the total staged bytes for the track. |
| `POST /api/batches/{batch}/prepare` | `200` NDJSON or JSON | Prepares the complete album and wipes scratch before delivering the final outcome. |
| `DELETE /api/batches/{batch}` | `200` JSON | Wipes a staged batch owned by the caller, closes its ID and returns `{"status":"cancelled","closed":true}`. If nothing is staged, it closes the ID and returns `410 batch_expired` with `"closed":true`. While another request is active, it returns `409 request_busy` and does neither. |

All application responses are private and uncached. Static files and the browser page are also Access-gated.

### Upload an album

Generate a lowercase UUID for `{batch}`. Use each ID for one upload only. Once a batch that accepted a chunk ends, or you cancel it, its ID is closed and later requests with it return `410 batch_expired`. The container can [forget a closed ID](#confirm-that-audio-is-gone). Send the first chunk to track `0` to open the batch and start the container if it is asleep. Number tracks from zero in album order. Finish each track before starting the next. Limits are 256 tracks, 1 GiB per track, and 2 GiB total.

Each upload uses `Content-Type: application/octet-stream` and the following headers. Send exactly 32 MiB per chunk until the final chunk of a track, which can be smaller.

| Header | Value |
| --- | --- |
| `Content-Length` | Bytes in this request, from 1 through 33,554,432 |
| `X-Track-Size` | Total track length in bytes |
| `X-Chunk-Offset` | Byte offset into the track, starting at 0 and increasing by 33,554,432 |
| `X-Chunk-SHA256` | Lowercase hexadecimal SHA-256 digest of the request body |

Retry a transient failure with the same batch, track, offset, and bytes. An interrupted request discards only its own bytes, as soon as it ends. Every chunk that returned `200` stays staged, so resume with the request that failed. The server can acknowledge a previously accepted chunk using its digest. Start at track `0` with a fresh UUID after `410 batch_expired`.

### How long staged audio stays

Audio from an unfinished batch expires five minutes after the last chunk that returned `200`.

- A resent chunk that the server already holds also returns `200`, so it restarts the five minutes.
- A request that is cut short or times out does not restart them.
- The drop box cannot delete audio while a request is active. If the five minutes end first, the audio stays until that request ends. A chunk upload can run for about ten minutes and a preparation for about 20 minutes.
- If that active request is a chunk that then returns `200`, the batch stays and the five minutes restart.

Closing the connection does not delete accepted chunks. Send `DELETE` to delete them sooner.

### Prepare and review

Send `Content-Type: application/json`, `Content-Length` of 1–1024 bytes, and a body such as `{"trackCount":10}`. Set `Accept: application/json` or append `?format=json` for one JSON object. The default is `application/x-ndjson`, with `{"status":"working"}` heartbeats followed by a final object. JSON responses can contain leading whitespace heartbeats. Read through the end of the response and parse the final outcome. Preparation can take up to 20 minutes.

| Final `status` | Fields |
| --- | --- |
| `prepared` | `mode` (`prep-only`), `trackCount`, `release`, `coverEmbedded` |
| `needs-review` | `reason` and `candidates`, the ranked list of MusicBrainz releases returned by matching. The list can be empty. |
| `failed` | `reason`, with `code` for pipeline execution errors |

Each candidate and prepared `release` has `id` (MusicBrainz release UUID), `artist`, `title`, `edition`, and `tracks`. To override a match, choose a candidate or supply the exact MusicBrainz release UUID, upload the original FLACs under a new batch UUID, and prepare with `{"trackCount":10,"mb_release_id":"11111111-aaaa-4444-8888-555555555555"}`. The release ID selects an edition. A match that contradicts source positions or MusicBrainz IDs still returns `needs-review`. Disc or track totals in the source tags must also match the release. For example, files tagged `DISCTOTAL=2` do not match a one-disc edition. Repeated titles require `TRACKNUMBER` and, on multi-disc releases, `DISCNUMBER`. Check those tags on copies before retrying. Every final outcome, including `needs-review`, follows the scratch wipe.

### Errors and retries

Application errors before preparation starts use a non-2xx HTTP status and a JSON body with `code` and `reason`. Read `Retry-After` as seconds when present.

Every response carries an `X-Request-Id` header. Error bodies repeat it as `request_id` and end `reason` with `(reference <id>)`. Quote that reference when you report a problem.

| HTTP | Codes | Caller action |
| --- | --- | --- |
| `400` | `invalid_chunk_headers`, `invalid_header`, `invalid_chunk`, `invalid_prepare`, `invalid_release_id` | Correct the request. |
| `400` | `incomplete_body` | The request body was cut short. Send the same request again. |
| `403` | `access_required`, `origin_required`, `invalid_subject` | Check the Access application, credentials, and Origin rules. |
| `404`, `405` | `unknown_route`, `method_not_allowed` | Check the path and method. |
| `408` | `upload_timeout` | The chunk took more than ten minutes, so the batch has expired. Start a fresh batch. |
| `408` | `prepare_timeout` | Send the same request again. |
| `409` | `batch_active`, `request_busy` | Retry the same request after `Retry-After`. |
| `409` | `upload_order`, `chunk_conflict`, `upload_incomplete` | Correct the workflow and upload a fresh batch. |
| `410` | `batch_expired` | The batch is absent for this identity, or its ID is closed. Upload again under a new UUID if needed. |
| `413` | `invalid_body_length`, `album_too_large` | Check content lengths and limits. |
| `422` | `checksum_mismatch` | Verify the source bytes and upload a fresh batch. |
| `500` | `internal_error` | Check the session before retrying. |
| `503` | `container_unavailable` | Retry after `Retry-After`. A subsequent `410` means the batch needs to be uploaded again. |

The drop box prepares a batch at most once. It keeps the batch when a prepare request is interrupted before its complete body arrives. After that, the batch ends with the request, even if the connection is lost. If a prepare response ends without a final object, its outcome is unknown. If you choose to prepare again, start a fresh batch. To cancel an in-flight preparation you initiated, close the response stream and use `DELETE`, retrying `request_busy` as indicated.

### Confirm that audio is gone

`200` with `"status":"cancelled"` or `410 batch_expired` means that the drop box holds no audio for the batch now. After any other reply, or none, the audio can still be staged.

A first chunk can still be on its way when `DELETE` arrives, and it could open the batch again. So the reply proves that the audio is gone only if every first chunk that you sent, including each retry, got a definite reply. A definite reply is `200` or a JSON error below `500`.

If a first chunk got no definite reply, treat the cleanup as unconfirmed:

- `"closed":true` means that the container refuses a late first chunk for this ID. This is protection, not proof. The container keeps only the last 1,024 closed IDs in memory and loses them when it restarts.
- A reply without `closed` gives no such protection. A stopped container answers `410` this way. Retry `DELETE`.
- If a late first chunk is stored, it [expires](#how-long-staged-audio-stays) like any other.

## Python CLI

Set `DROPBOX_URL` to your authorized HTTPS origin, and provide `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET` in the environment. The client uses the Python standard library. It uploads subfolders recursively, skips macOS metadata files, sorts tracks by relative path with numeric ordering, and prepares supplied album folders sequentially.

```sh
python3 scripts/dropbox-client.py --json info
python3 scripts/dropbox-client.py --json info --wake
python3 scripts/dropbox-client.py --json upload ./album-one ./album-two
python3 scripts/dropbox-client.py --json upload ./album-one --mb-release-id 11111111-aaaa-4444-8888-555555555555
python3 scripts/dropbox-client.py --json cancel aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee
```

Use `--url` to select an origin and `--retries` to change the per-request retry count (default 8). The client retries transient `409` and `503` responses, interrupted request bodies, prepare requests that time out, and connection resets on reads and chunk uploads. It keeps the batch ID and bytes stable across retries. With `--json`, uploads return one object with a top-level `status` and an `albums` array containing each folder's outcome and its `batchId` when one was allocated.

When an upload fails or you press Ctrl-C, the client sends `DELETE` and retries a busy or unavailable drop box for up to two minutes. It waits at least as long as `Retry-After`, whatever `--retries` says. The result then includes these fields:

| Field | Value |
| --- | --- |
| `cleanup` | `confirmed` when the audio is proven gone under the rules above, otherwise `unconfirmed` |
| `cleanupReason` | Why the cleanup is unconfirmed |
| `failure` | The original error, when Ctrl-C stopped the cleanup after a failed upload |

After Ctrl-C the result is one object with `"status":"cancelled"` and `"code":"interrupted"`. That status means only that the command stopped. Read `cleanup` to learn whether the audio is gone. The `cancel` command follows `--retries`. It always returns `unconfirmed`, because it does not know what the upload sent. Its `status` and `cleanupReason` say whether the drop box holds the batch now.

Exit codes are `0` for success, `2` for needs review or command-line usage errors, `1` for a failed request or album, and `130` for interruption.
