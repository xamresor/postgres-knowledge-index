# Secret rotation of the doc-search vectors (`KI_VECTOR_KEY`)

Postgres backend only. Optional. Off by default.

## What it does, in plain words

Doc search stores one list of 768 numbers (a vector) per piece of text. Anyone who knows the open
embedding model can feed the vectors back through an inversion tool and get a rough copy of the text.

With `KI_VECTOR_KEY` set, every vector is turned in space by a secret rotation before it is stored.
A rotation moves all vectors the same way, so the angle between any two stays the same. Search compares
angles (cosine distance), so it works exactly as before. A stolen database holds turned vectors. Without
the key they do not match the open model, so the inversion gives noise.

## Setup

1. Make a key and put it in `.env` (a secret; never in git): `KI_VECTOR_KEY=<a long random string>`.
2. Run `ki build`. The first build with a key drops the stored vectors and makes all of them again,
   rotated. Build time grows by the embedding time of the whole corpus.
3. Search needs the same key in the server's environment as the build had.

Without the variable nothing changes: no matrix is made, no vector is touched.

## How it works

- Key to matrix: `seed = HMAC-SHA256(key, "ki-vector-rotation-v1")`. A seeded random generator fills a
  768 x 768 Gaussian matrix. Gram-Schmidt makes its rows orthonormal. The result Q is orthogonal
  (`Q^T Q = I`), so `|Qv| = |v|` and `Qa . Qb = a . b`.
- Write: the embedding endpoint returns `v`; the database gets `Qv`. Query: the question vector is
  rotated the same way before the nearest-neighbour search.
- Keyword (BM25) search does not use vectors and needs no key.
- `doc_chunks.text_key` is an HMAC-SHA256 of the chunk with the same key: an edited document finds the vectors of its
  unchanged chunks by it, and a stolen database does not confirm a guessed sentence.
- Code: `bin/vector_key.py` (matrix, rotation, fingerprint); `bin/pg_docs.py` (write and search).

## Fingerprint and refusals

The table `meta` holds `vector_key_fp` = first 16 hex digits of `sha256(key)` (empty when no key).

- Search with a key that differs from the stored fingerprint, or without a key on rotated vectors, or with
  a key on plain vectors: refused with "the vectors were built with another KI_VECTOR_KEY: rebuild with
  `ki build`". Nothing is returned, because the numbers would be wrong, not just worse.
- `ki build` with a changed key (new, removed or replaced) drops all stored vectors, makes them again
  and writes the new fingerprint. A build with no embedder (`KI_EMBED_BACKEND=none`) leaves them alone.

## Cost

Measured on the dev laptop, pure Python (no numpy; the core stays dependency-free):

| step | time |
|---|---|
| build Q (once per key, then cached) | about 25 s |
| read Q from the cache file | under 1 s (4.7 MB) |
| rotate one vector | about 20 ms |

The cache is `<out>/vector-rotation-<fingerprint>.bin` (`graphify-out/` in a checkout), mode 0600. It is
as secret as the key: Q is what the key buys. Keep it out of git and backups you do not trust. Deleting
it only costs one rebuild of Q. A full rebuild of 10,000 chunks adds about 3 minutes of rotation.

## What it does not do

- It does not hide the text from someone who has the key (or the running server). It only protects a
  copied database.
- The document text itself is not covered. Keep the add-on `docs-text` off if the text is the secret.
- An attacker with the database and a few known text/vector pairs from the open model can solve for Q
  (it is a known-plaintext attack on a linear map). The rotation raises the bar; it is not encryption.
- Changing the key means a full re-embed. There is no re-rotation of old vectors.
