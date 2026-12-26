# Public website

The public site is a static walkthrough of recorded experiments. It has no API, database, sign-in, payment credentials, telemetry or third-party requests. The demo switches between approved recordings in the visitor's browser. Keep the local Command Center, its operator page and its SQLite store separate.

## Build and preview

From the project root with Python 3.12 and the demo dependencies installed:

```sh
python -m scripts.build_public
python -m scripts.preview_public
```

Open [the preview](http://127.0.0.1:18852/). The preview process binds to loopback and compiles the files at startup. Restart it after changing the source. The production package is `dist/sentinel-public.zip`. Publish only that archive. The repository contains research, a local runtime and unrelated build artifacts that have no place on the public origin.

The builder checks recorded Stripe charges, refunds and receipt checksums through `ablate.judge_evidence` before producing the package. The case pages show shortened identifiers. The ZIP has root HTML, a 404 page, a header policy and seven versioned assets. Inspect the result with:

```sh
python -m zipfile -l dist/sentinel-public.zip
python -m pytest tests/guard/test_public_site.py -q
```

## Hosting and launch checks

The deployment target is a static CDN at the root of a dedicated HTTPS hostname. The package uses [Cloudflare Pages static header rules](https://developers.cloudflare.com/pages/configuration/headers/). With publication approval, the [Pages dashboard Direct Upload flow](https://developers.cloudflare.com/pages/get-started/direct-upload/) accepts the ZIP. On another provider, translate `web/_headers` into equivalent hosting rules. No service secrets or server-side functions are needed.

1. Use an approved account and review bandwidth and billing terms. Publish to a preview hostname first.
2. Verify the home page in a signed-out browser. Check both retry choices, all six cases, keyboard dismissal, mobile navigation, the guide, captions and seeking in the film.
3. Check the delivered headers. HTML should revalidate, hashed assets should cache for a year, and a byte-range request to the video should return 206. Confirm that unknown paths and the local operator and API paths return 404.
4. Test representative load on an authorized staging hostname against the expected traffic peak. Monitor regional latency, cache hits, transfer, playback failures and 5xx responses. Confirm capacity, spend limits and rollback before cutover. Local functional tests do not establish public throughput.
5. Keep the previous verified archive for rollback. If an issue appears, restore that release and confirm its referenced assets load.

## Traffic budget

The initial page needs six same-origin files totaling about 475 kB before transfer compression. The 6.90 MB film and English captions load on request. A million cold page views would transfer roughly 475 GB before compression. If 10% also watch the full demo, allow roughly another 690 GB. These estimates exclude protocol overhead, retries and browser caching. A million monthly visits and a million simultaneous viewers require different capacity plans.

This site demonstrates research results. Operating the actual payment runtime for customers would require a separate deployment, access controls, tenant isolation, durability and recovery testing, and payment-provider review.
