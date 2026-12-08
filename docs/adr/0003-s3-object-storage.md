# 3. S3 for immutable originals

Status: Accepted (Reid, 2026-12-08, RC1-738 decision log).

## Decision
Store original artifacts in Amazon S3, because S3 is the simulated customer's cloud. boto3 with a bucket-scoped
IAM policy; MinIO locally. Keep the provider swappable by configuration: endpoint, region and keys from the
environment; Postgres stores object keys, never URLs; objects are keyed by our own SHA-256, never the ETag;
reviewers get short-lived presigned URLs; the bucket CORS configuration is versioned in this repository.

## Alternatives
Cloudflare R2 was considered and dropped: another project already shows Cloudflare depth, R2 here would be a
bucket behind the S3 API that adds a vendor, and egress savings at demo volume are negligible.

## Consequences
- The object is written before the case transaction commits, so a failure leaves at most an unreferenced object.
