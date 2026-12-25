# Delta Chat WebPreview Bot

Delta Chat bot designed to save web pages as complete, single self-contained HTML files (including images, CSS, fonts, and assets) using `monolith` and send them back to the chat as attachments.

## Features

- 🖼️ **Animated WebP Support:** Automatically preserves multi-frame animation when downloading, converting, and resizing GIF images or animated WebP files, converting them into featherweight Animated WebP files (maintaining frame rate, loops, and transparency).
- 📄 **Compressed Reader Mode (`/preview <url>`):** Compile webpages into highly compressed, clutter-free reader views using Mozilla's Readability. All images are automatically downloaded, optimized, resized, and inlined as Base64 (with responsive/lazy-loading attributes like srcset and data-src stripped to guarantee offline/local rendering).
- ⚡ **AI Summarization (`/tldr [url]`, Voice Messages & Previews):** Generate 1-2 paragraph AI summaries (or key bullet points) of articles, text messages, or voice/audio recordings using Google Gemini API (`GEMINI_API_KEY`). Previews generated with `/preview` or `/webxdc` automatically include a concise 1-paragraph TL;DR above the link. Replying `/tldr` to any message (links, text, or voice notes) or entering `/tldr <text>` generates a summary directly. Summaries are automatically cached in SQLite for 24 hours per URL/text/audio hash, language, and mode to conserve API quota and provide instant (<10ms) responses.
- 🎙️ **Voice Message & Audio Intelligence (`/ai` & `/tldr`):** Transcribe, summarize, or query voice notes and audio files (OGG/Opus, MP3, AAC, M4A, WAV, FLAC, WebM). Reply `/ai` to any voice message without a prompt to get a transcription and overview, or ask specific questions (e.g. `/ai what did they decide about the deadline?`). Reply `/tldr` to a voice note to receive a concise summary of key points and action items. Supports audio attachments up to 20 MB.
- 📑 **PDF & Video Analysis (`/ai`):** Send or reply `/ai` to a PDF document or a video (MP4, MOV, WebM, MPEG, AVI, 3GP, FLV, WMV) to get a summary, or ask a question about it (e.g. `/ai what is the total on page 3?`). The file goes to Gemini directly, up to 14 MB; PDFs and videos get a longer time budget. Photos and audio keep their 20 MB limit.
- 🌐 **Per-Chat Summary Language (`/lang <code>`):** Set target summary language for each chat (e.g. `/lang AUTO` (default, matches article language), `/lang RU`, `/lang EN`, `/lang DE`).
- 📱 **WebXDC App Packaging (`/webxdc <url>`):** Generate a standalone WebXDC application (`.xdc` ZIP container with `index.html`, `manifest.toml`, and `icon.png`) from any web page and send it into the chat for interactive offline viewing.
- ⚡ **Full Page Archiving (`/archive <url>`):** Save complete pages as full interactive archives with JavaScript enabled using `monolith`. Proactively compresses and optimizes heavy base64-encoded image payloads post-generation to keep files tiny.
- 💬 **Quote Reply Parsing:** Reply with `/preview` or `/archive` (without a URL) to any message containing links, and the bot will automatically extract and capture the first link in the quoted text.
- ⏱️ **Rate Limiting:** Protects against abuse by rate-limiting regular users (15-second debounce) while allowing admins unlimited generations.
- 🔄 **Multiple Mail Relays:** Supports multiple mail servers. Relay selection and failover are handled by the Delta Chat core (2.61+), which sends via the newest relay first and falls back to the next one if a relay is unreachable.
- 🛡️ **Secure Administration:** Claim ownership with `/initadmin <token>`; the administrator is recognised by the key fingerprint. Admins bypass rate limits and have exclusive control over relays and statistics.
- 🧹 **Automatic Cache Rotation & Efficiency Tracking:** Keeps disk usage low by automatically purging compiled HTML cache previews, banners, and AI summaries older than 24 hours. Tracks granular cache hits and misses in SQLite across OG cards, reader files, and AI summaries, reporting real-time cache efficiency and hit ratios via `/stats`.
- 💾 **Direct File Downloads:** Automatically detects URLs pointing to document files (PDF, EPUB, DjVu, MS Office, LibreOffice, plain text/data files). Instead of attempting an HTML preview, the bot offers a `/download` command in groups or directly downloads/attaches the file in private chats (up to 50 MB limits, with chunked streaming).
- 🤖 **Jina.ai Fallback Support:** Integrated Jina AI Reader (`r.jina.ai`) to resolve webpage titles, preview banners, and markdown-to-HTML text contents if the target site blocks standard user agents or readability parser fails to extract meaningful data (e.g. on anti-bot challenge pages), displaying a `🤖🌐` prefix. When Reader is requested, the bot checks the configured API key balance in a background thread, so the reply is not delayed, at most once an hour and privately warns the administrator in Delta Chat below 1,000,000 tokens. HTTP 402 (Payment Required) triggers a separate warning. Each warning is limited to once every 24 hours, with cooldowns persisted across restarts; there is no background polling. It automatically filters boilerplate navigation, ads, and footers, and strips tracking pixels/broken images to preserve privacy and presentation.
- 📺 **Invidious & YT Bot Redirection:** Detects Invidious instances (alternative YouTube front-ends) by checking page description metadata. If `YT Bot` is present in the chat, the bot extracts the video ID and redirects it to a standard `youtu.be` link to be processed by `YT Bot`, completely bypassing WebPreview generation. Detected domains are suggested to the admin in `/invidious_list` and registered with `/invidious_add` (`INVIDIOUS_AUTO_LEARN=true` registers them at once).
- 🏛️ **Web Archive / KaraKeep / Archive.today / Ghostarchive Integration (`/keep <url>`):** Asynchronously save webpages across archiving services. When executed by the bot administrator with a configured [KaraKeep](https://karakeep.app/) instance, the URL is saved to KaraKeep first (with confirmation sent privately). The bot then attempts to archive the URL to the **Web Archive (Wayback Machine)** using a 120s timeout and official **Save Page Now 2 (SPN2)** authenticated API support. Only if the Web Archive fails or is unavailable does the bot fall back to **Archive.today** (with active mirror failover and optional proxy routing via `ARCHIVE_TODAY_PROXY_URL`) and **Ghostarchive** (`ghostarchive.org`).
- 📱 **Telegram Post Previews (`t.me`):** Detects Telegram post links and scrapes them directly from the static public preview feed (`https://t.me/s/{channel}/{post_id}`), bypassing any JavaScript requirements. Extracts the post author, text content with preserved line breaks, and media/thumbnails. Caches the extracted markdown in the local SQLite database so `/preview` and `/archive` commands run entirely offline/instantaneously. When **TG Bridge** (`deltachat_telegram_bridge`) is present in the chat, Web Preview automatically yields Telegram post links to TG Bridge to avoid duplicate previews and ensure rich posts, media albums, and videos are delivered via TG Bridge's native MTProto / WebXDC integration.
- 🗺️ **Google Maps Links:** Previews of Google Maps links (including `maps.app.goo.gl` short links) show a real map of the place with a marker, drawn from OpenStreetMap tiles; names and addresses are looked up via Nominatim when the link has no coordinates.
- 📸 **Instagram & OGInstagram Embeds:** Detects Instagram links (`instagram.com`, `instagr.am`, `oginstagram.com` for posts, reels, stories, profiles) and seamlessly resolves them via the [OGInstagram](https://github.com/seirenkr/OGInstagram) embed proxy. Bypasses Instagram login walls and CDN hotlink blocks, extracting author names, full captions, accessibility/alt descriptions, and direct unblocked images. Preview cards cleanly display the post caption right beneath the image above the source author link, without cluttering action buttons.
- 🐦 **X/Twitter Post Previews:** Links to posts on `x.com` and `twitter.com` (also `www.`/`mobile.`, `fxtwitter.com` and `fixupx.com`) are read through the [FxEmbed](https://github.com/FxEmbed/FxEmbed) JSON API ([docs](https://docs.fxembed.com/api/introduction)): author, full text, photos (several as one collage in the card, all of them in the `/preview` page), video or GIF as its thumbnail with the length, poll results and the quoted post. The card links to the address you sent. **Post addresses go to a third party:** for every post previewed, the bot asks `api.fxtwitter.com` for it by its ID (nothing about the chat or the sender is sent; the service sees the bot's IP address and its `deltachat-webpreview` User-Agent), and pictures come from X's media servers and, for several photos, from `mosaic.fxtwitter.com`. Point `FXEMBED_API_URL` at your own instance, or set it to `off` to disable. When the service gives no post (deleted, private, service down), the link is handled like any other page; after a network error, HTTP 429 or a 5xx answer that result is not cached, so the next request asks again.
- 🔇 **Chat-Specific Toggle (`/webpreview [on|off]`):** Turn off automatic link previews in specific group or private chats. When disabled, the bot reacts only when explicit commands like `/preview`, `/archive`, or `/keep` are run manually (by typing the command or replying to a link).
- 🐳 **Docker Ready:** Built with a multi-stage Docker build compiling Rust-based `monolith` and packing it into a slim Python runtime.

## Setup

1. **Clone the repository:**

   ```bash
   git clone https://github.com/mrgluek/deltachat_webpreview
   cd deltachat_webpreview
   ```

2. **Configure Email and Admin (Optional):**
   Skip this step and the bot creates its own account at first start: the Delta Chat core (2.62+) picks the fastest chatmail relay from its built-in list and later adds further relays in the background.

   To choose the account yourself, initialize it with an email and password, or with `DCACCOUNT:server.tld` for an account on a specific chatmail relay:

   ```bash
   docker compose run --rm webpreview_bot python bot.py init bot-email@example.com your_password
   docker compose run --rm webpreview_bot python bot.py init DCACCOUNT:server.tld
   ```

   The admin can be set on the server (`docker compose run --rm webpreview_bot python set_admin.py`, see [Admin Management](#admin-management)) or later inside the bot chat with the `/initadmin <token>` command.

3. **Start the Bot:**

   ```bash
   docker compose up -d
   docker compose logs -f
   ```

   *Note: If it's a new account, a QR code will be printed to the logs for linking your Delta Chat device.*

   *Updates:* run `./update.sh` (e.g. from cron) to deploy the newest release: the highest `vX.Y.Z` tag, from GitHub or, when GitHub is unreachable, from the Forgejo mirror; `-f` rebuilds the container without changes. Commits on `main` that are not released yet are not deployed. In `.env.local`, `UPDATE_REF=v2.17.1` stays on that release (to roll back; remove it to follow new releases again), `UPDATE_REF=main` follows the branch, and `MONITOR_URL` pings a healthcheck on start, success and failure. Build and update as root: `./data` and `./webpreview` belong to uid 10001 with mode 0700, and a build started by another user can fail on them (`can't stat '.../data'`, seen with Docker's classic builder).

4. **Claim Admin Ownership:**
   While the bot has no administrator, its log shows a line with `/initadmin <token>` (`docker compose logs webpreview_bot | grep initadmin`). Send that line to the bot in a private message to become the administrator. Set `ADMIN_INIT_TOKEN` in `.env` to choose the token yourself.

## Configuration

The bot can be configured using environment variables in `docker-compose.yml` or a `.env` file (you can copy `.env.example` to `.env` as a template):

| Variable | Description | Default |
| --- | --- | --- |
| `DISPLAY_NAME` | Custom display name for the Delta Chat bot profile. | `WebPreview Bot` |
| `STATUS_TEXT` | Custom bio/status description for the Delta Chat bot profile. | `I generate single-file HTML web previews in chats and groups...` |
| `ALLOWED_BOT_EMAILS` | Comma-separated list of allowed bot emails. | *(Empty)* |
| `INVIDIOUS_AUTO_LEARN` | Register the domain of any page that describes itself as an Invidious front-end. Off: it is only suggested in `/invidious_list`. | `false` |
| `ADMIN_INIT_TOKEN` | Token for `/initadmin` while there is no administrator, at least 8 characters. Empty: a random one is written to the log. | *(Empty)* |
| `OGINSTAGRAM_HOST` | Hostname of the [OGInstagram](https://github.com/seirenkr/OGInstagram) proxy instance for Instagram post/reel/profile embeds. It may be on a private address (a container next to the bot): then the bot's Instagram lookups and the pictures the instance names reach that host and port, directly; links sent by users to it are refused like any private address. | `oginstagram.com` |
| `FXEMBED_API_URL` | Base URL of the [FxEmbed](https://github.com/FxEmbed/FxEmbed) API used for X/Twitter post previews. **The ID of each previewed post is sent to it.** Empty, `off`, `false`, `0`, `no`, `none` or `disabled` turns it off. The API request follows no redirect (give the final address) and has 10 seconds in all. An own instance may be on a private address (a container next to the bot): then only the bot's API requests reach that host and port, directly; links sent by users to it are refused like any private address, and so are pictures on it. Requests to a public address follow the same proxy rules as other fetches (`PROXY_DOMAINS`). | `https://api.fxtwitter.com` |
| `JINA_API_KEY` | Optional API Key for Jina Reader (`r.jina.ai`) to raise rate limits (from 20 req/min to 500+). | *(Empty)* |
| `JINA_PROXY_URL` | Optional dedicated proxy server URL for routing Jina Reader requests (if unset, Jina queries run directly). | *(Empty)* |
| `GEMINI_API_KEY` | Optional Google Gemini API Key for enabling article TL;DR summarization (`/tldr`), AI question answering (`/ai`), and automatic short summaries in previews. | *(Empty)* |
| `GEMINI_SEARCH_API_KEY` | Optional paid Gemini key that enables `/google` (answers grounded in live Google Search). Search is not available on the free tier, so this key is used for `/google` only; everything else stays on `GEMINI_API_KEY`. If it is rejected (HTTP 401/402/403, e.g. prepaid credits depleted) `/google` pauses for an hour. | *(Empty)* |
| `GEMINI_SEARCH_MODELS` | Optional comma-separated models `/google` tries in order. Empty uses `GEMINI_MODELS` without Gemma (Gemma cannot use Google Search). | *(Empty)* |
| `GEMINI_SEARCH_THINKING` | Reasoning depth for `/google`: `minimal`, `low`, `medium`, `high`, or empty for the model default. Reasoning tokens are billed as output, so lower is cheaper and faster. | `low` |
| `GOOGLE_CACHE_MINUTES` | Minutes an identical `/google` question (same text and chat language) is answered from memory instead of a new paid request. `0` turns it off. | `60` |
| `GOOGLE_DAILY_LIMIT` | Most `/google` searches per rolling 24 hours for all users together. `0` means no limit. | `100` |
| `GOOGLE_USER_DAILY_LIMIT` | Most `/google` searches per user per rolling 24 hours; the bot admin is exempt. `0` means no limit. | `10` |
| `AI_DAILY_LIMIT` | Most AI requests (`/ai`, `/tldr`, summaries in previews) per rolling 24 hours for all users together. Cached answers are free, the bot admin is exempt, `0` means no limit. When it is reached, previews are sent without a summary. | `300` |
| `AI_USER_DAILY_LIMIT` | The same per user. | `50` |
| `GEMINI_MODELS` | Optional comma-separated list of Gemini/Gemma models for automatic fallback on rate limit (HTTP 429), overload (5xx), timeouts or retired models (HTTP 404, 24h cooldown). | `gemini-4-hydrogen,gemini-3.8-flash,gemini-3.7-flash,gemini-3.6-flash,gemini-3.5-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemma-4-31b-it,gemma-4-26b-a4b-it` |
| `GEMINI_TOOLS` | Optional comma-separated built-in Gemini tools for `/ai` only: `code_execution` (runs Python for exact maths), `url_context` (the model reads links itself), `google_search` (live web search, needs a paid Gemini key). Off by default. If a model or key rejects the tools, the same model is retried without them. Gemma models never get tools; answers are not cached for 24h while `google_search` is on. | *(Empty)* |
| `AI_CONTEXT_CHARS` | Characters of article or quoted text `/ai` sends to the model as context (1000-200000). A larger value lets `/ai` read long articles whole, at the cost of slower answers and more tokens. | `16000` |
| `AI_MAX_OUTPUT_TOKENS` | Output cap for `/ai` answers in tokens (512-16384). Thinking models spend part of it on reasoning; answer length is set by `AI_ANSWER_STYLE`. | `4096` |
| `AI_ANSWER_STYLE` | Optional wording that tells `/ai` and `/google` how long and deep to answer; it goes into the prompt as is (max 1500 characters). Empty uses the built-in default: a direct answer without filler for simple questions, a reasoned answer for complex ones. | *(built-in)* |
| `AI_SUMMARY_TOKENS` / `AI_SHORT_SUMMARY_TOKENS` | Output limits in tokens (512-16384) for `/tldr` and voice-message summaries, and for the one-paragraph TL;DR in previews. Thinking models count reasoning against the limit (Gemini 4 Hydrogen averages about 700 answer + 1200 thinking tokens), so 2048 is tight and 3072 is safer for the short one. `/ai` has `AI_MAX_OUTPUT_TOKENS`. | `4096` / `2048` |
| `AI_SUMMARY_CONTEXT_CHARS` | Characters of page text a summary reads (1000-200000). `/ai` has `AI_CONTEXT_CHARS`. | `20000` |
| `AI_RETRY_MAX_TOKENS` | A cut-off answer (Gemini `MAX_TOKENS`, OpenRouter `length`) or an empty one (reasoning used the whole limit) is logged at WARNING (model, finish reason, token counts, no text) and retried once per request with twice the limit, up to this many tokens (1024-65536). `/google` is not retried. | `16384` |
| `AI_THINKING` | Optional reasoning depth for Gemini answers other than `/google`: `minimal`, `low`, `medium`, `high`. Empty = the model's default; Gemma never gets it. | *(Empty)* |
| `OPENROUTER_EXTRA_TOKENS` | Tokens added to every OpenRouter request on top of the answer limit, as room for models that reason first (0-16384). | `2048` |
| `AI_CHAIN` | Optional single AI chain that replaces `GEMINI_MODELS` + `OPENROUTER_MODELS` when set: comma-separated `provider:model` steps tried in order, providers `gemini` and `openrouter`, any order, repeats allowed. Example: `AI_CHAIN=openrouter:anthropic/claude-haiku-5.5,gemini:gemini-4-hydrogen,gemini:gemini-3.8-flash`. Each step is tried once; a failed model is skipped for 90 s after HTTP 5xx, 5 min after a timeout, 1 h after a rate limit; a provider whose models are all cooling down is skipped without waiting. OpenRouter (so Haiku) cannot take audio: for a voice message its steps are skipped at once, with no call, wait or cooldown, and the request goes on to the next Gemini step; text and images still try Haiku first. `/google` ignores it. Every answer writes one log line (which model answered, which steps failed or were skipped and why), and each model call is counted in the `ai_chain_log` table. Unset = the compatible default: all `GEMINI_MODELS`, then all `OPENROUTER_MODELS`. | *(Empty)* |
| `OPENROUTER_TIME_BUDGET` | Seconds the OpenRouter models may spend per request (5-600). Gemini's budget is `GEMINI_TIME_BUDGET`. | `60` |
| `GEMINI_TIME_BUDGET` | Total seconds the whole Gemini chain may spend before handing over to OpenRouter. The chain also stops after 2 timeouts in a row. | `30` |
| `OPENROUTER_API_KEY` | Optional [OpenRouter](https://openrouter.ai/keys) API key. Used as the last-resort fallback when every Gemini model fails (or as the only AI backend if `GEMINI_API_KEY` is empty). Text and images only — voice/audio summaries still require Gemini. | *(Empty)* |
| `OPENROUTER_MODELS` | Optional comma-separated OpenRouter models tried in order (each empty answer is retried once, the whole chain is capped at 60s). Answers from moderation classifiers (`*safety*`, `*guard*`) are discarded. Every AI reply names the model that produced it, e.g. `🤖 **AI** *(gemini-3.8-flash)*:`. | `nvidia/nemotron-3-ultra-550b-a55b:free,nvidia/nemotron-3-super-120b-a12b:free,qwen/qwen3.8-27b:free,google/gemma-4-31b-it:free,dots-studio/dots-3-note-preview:free,openrouter/free` |
| `PROXY_URL` | Optional proxy server URL to route matching domains through (e.g. `http://127.0.0.1:8118` or `socks5://127.0.0.1:9050`). `RU_PROXY` is also recognized as an alias. It is **not** sent to Jina or any other third party (since 2.33.0); `/archive` reaches it through the bot's local filtering proxy, so monolith never sees the credentials. | *(Empty)* |
| `RU_PROXY` | Optional alias for `PROXY_URL` (shares configuration with YT Bot). | *(Empty)* |
| `PROXY_DOMAINS` | Comma-separated list of domain suffixes to route via `PROXY_URL`. Automatically supports Cyrillic/internationalized domains and Punycode (e.g. `.ru, .su, .рф`). | `.ru` |
| `INSTAGRAM_PROXY_URL` | Optional dedicated proxy URL (e.g. home residential router) for routing Instagram/OGInstagram requests and preview image downloads to bypass Cloudflare/datacenter IP limits. | *(Empty)* |
| `KARAKEEP_URL` | The base URL of your KaraKeep instance (e.g., `https://keep.gluek.info`). | *(Empty)* |
| `KARAKEEP_API_KEY` | The API Key for authenticating with your KaraKeep instance. | *(Empty)* |
| `KARAKEEP_TAGS` | Optional comma-separated list of tags to automatically attach to saved bookmarks (e.g., `deltachat`). | *(Empty)* |
| `ARCHIVE_TODAY_MIRRORS` | Comma-separated list of Archive.today mirror URLs to try sequentially when archiving. | `https://archive.ph,https://archive.is,https://archive.today,https://archive.li,https://archive.vn,https://archive.md` |
| `ARCHIVE_TODAY_PROXY_URL` | Optional dedicated proxy URL (e.g. `socks5://127.0.0.1:9050` or `http://proxy:8080`) to route Archive.today & Ghostarchive requests through to bypass Cloudflare/datacenter 429/403 blocks (falls back to `PROXY_URL` if set). | *(Empty)* |
| `WAYBACK_ACCESS_KEY` | Optional Internet Archive S3 Access Key for authenticated [SPN2 API](https://archive.org/account/s3.php) saves (bypasses anonymous 403 blocks & raises rate limits). | *(Empty)* |
| `WAYBACK_SECRET_KEY` | Optional Internet Archive S3 Secret Key for authenticated [SPN2 API](https://archive.org/account/s3.php) saves. | *(Empty)* |
| `JINA_CRAWL_PROXY_URL` | Dedicated proxy account for Jina's own crawler (sent as `X-Proxy-Url`), used only for domains in `PROXY_DOMAINS` and only when the bot's own fetch through `PROXY_URL` plus local readability extraction found no usable text. Use a separate account: Jina sees it. `PROXY_URL` is never sent. Unset: Jina is not called for those domains at all. | *(Empty)* |
| `HEAVY_JOB_SLOTS` | `/preview`, `/webxdc`, `/download`, `/keep`, `/tldr`, `/ai`, `/google` jobs at the same time. | `3` |
| `JINA_DAILY_LIMIT` | Jina Reader calls per 24 h for all users together (`0` = no limit). | `400` |
| `JINA_USER_DAILY_LIMIT` | Jina Reader calls per 24 h for one user (`0` = no limit). | `40` |
| `JINA_TIMEOUT_SECONDS` | Seconds one Jina Reader request may take, headers and body (Jina crawling through a proxy can need ~20 s). Invalid or non-positive: default; capped at `120`. A slow call holds a worker slot for this long. | `45` |
| `JINA_MAX_CONCURRENT` | Jina Reader requests that run at once, for all users and all paths (`/tldr`, reader mode, preview fallback). A call that finds no free slot waits at most `JINA_QUEUE_WAIT_SECONDS`, then fails like any other Jina failure. Invalid: default; out of range: clamped to `1`-`4`. | `2` |
| `JINA_QUEUE_WAIT_SECONDS` | How long a Jina call waits for a free `JINA_MAX_CONCURRENT` slot before it fails (the user can retry). `0` = fail at once. Invalid or negative: default; capped at `JINA_TIMEOUT_SECONDS`. A failed wait is not counted in the Jina budget and caches nothing. | `5` |
| `WEB_JOB_SLOTS` | Automatic link previews and direct image links that run at the same time. | `4` |
| `MAX_IMAGE_PIXELS` | Largest image the bot decodes (width x height), against decompression bombs and for peak memory: one job needs about 4 bytes per pixel, twice at the resize step. Only JPEG, PNG, GIF, WebP and BMP are decoded. Larger images get no preview, except JPEGs (camera photos), which are decoded at 1/2, 1/4 or 1/8 size when that fits. Invalid: default; out of range: clamped to `4000000`-`100000000`. | `20000000` |
| `MAX_PROGRESSIVE_JPEG_PIXELS` | Largest progressive (multi-scan) JPEG. The decoder holds the whole picture for these (2 to 8 bytes per pixel), whatever size the output is. | `25000000` |
| `ARCHIVE_ISOLATE` | `/archive` and `/previewjs`: the parts of the saved page do not load from the internet when it is opened. | `true` |
| `ARCHIVE_JAVASCRIPT` | Keep the page's JavaScript in archives. | `true` |
| `MONOLITH_SLOTS` | `/archive` and `/previewjs` runs (monolith processes) at the same time. | `1` |
| `MONOLITH_MEMORY_MB` | Memory one monolith run may allocate; a page that needs more fails with an error instead of taking the container down. `0` = no limit. | `1024` |
| `JOB_QUEUE_LIMIT` | Running plus waiting jobs per pool (auto, heavy, archive); further requests get a ⏱ reaction instead of piling up. | `24` |
| `HEAVY_HOURLY_GLOBAL` | `/preview`, `/archive`, `/webxdc`, `/download` and `/keep` jobs per hour, all chats together. | `200` |
| `HEAVY_HOURLY_CHAT` | The same, per chat. | `40` |
| `KEEP_HOURLY_LIMIT` | Submissions to archive.org / archive.today per hour for non-admins (`/keep`, 🏛️). | `30` |
| `CACHE_MAX_MB` | Size cap of `data/cache`; `/download` is refused above it and the hourly cleaner deletes the oldest files down to 80 %. | `1024` |
| `MIN_FREE_DISK_PERCENT` | `/download` is refused when less than this share of the disk is free (`0` = off). | `10` |
| `CHAT_SETTINGS_POLICY` | Who may change `/webpreview on\|off` and `/lang` in a group: `admin` (the bot administrator; in a 1:1 chat the user always may) or `members` (every member, the old behavior). | `admin` |
| `DELETE_DEVICE_AFTER` | Local message retention duration (in seconds) in the bot database. | `3600` (1 hour) |
| `DOWNLOAD_LIMIT` | Automatic download limit for incoming message attachments (in bytes). At `1` the core also defers every plain text message, which delays replies. | `65536` (64 KB) |

> [!TIP]
> **Internet Archive SPN2 API (`WAYBACK_ACCESS_KEY` & `WAYBACK_SECRET_KEY`)**:
> Unauthenticated Save Page Now requests can occasionally hit `403 Forbidden` or strict rate limits. Adding free S3 keys from [archive.org/account/s3.php](https://archive.org/account/s3.php) enables authenticated Save Page Now 2 (SPN2) API requests (`POST https://web.archive.org/save/` with `Authorization: LOW <access_key>:<secret_key>`), polling task statuses until snapshot completion with prioritized processing.

## Security and Limits

The bot fetches addresses chosen by chat members, so the fetching code is built to stay on the public internet and to stay small:

- **Destinations:** private, loopback, link-local, CGNAT (`100.64.0.0/10`), Docker and all other non-global addresses, in IPv4, IPv6 and mapped forms, are refused. A name is resolved once, every address is checked, and the connection goes to the checked address (DNS rebinding cannot swap it); a DNS error blocks the request. `/archive` and `/previewjs` run `monolith` behind a local filtering proxy that applies the same rules to every page asset and redirect, with a minimal environment (no API keys, no proxy credentials).
- **Time:** every socket has a wall-clock limit (20 s until the headers are in, 90 s in total; `/download` more), enforced by a reaper thread, so a server that sends one byte at a time cannot hold a worker.
- **Proxied domains (`PROXY_DOMAINS`):** the bot fetches the page itself through `PROXY_URL` and extracts text locally with readability; Jina is only a fallback, through the separate `JINA_CRAWL_PROXY_URL`. Every configured proxy is used through `CONNECT` to the address the bot resolved (TLS and the `Host` header keep the name), so an HTTP proxy must allow `CONNECT`, on port 80 too for plain `http` links; where it refuses, the bot connects directly. `monolith` behind the local proxy sends plain `http` assets as ordinary requests to the resolved address instead, one request per connection. Links with `user:password@`, or with a backslash in the host part, are not accepted.
- **Sizes:** pages are read up to 2 MB, images up to 10 MB and 20 megapixels (JPEG photos larger than that are decoded at a reduced size, progressive ones up to 25 megapixels; animations over 60 frames keep their first frame). Only common picture formats are decoded (JPEG, PNG, GIF, WebP, BMP), API answers up to 4 MB, `/download` up to 50 MB; every fetch also has a total deadline.
- **Work:** the limits in the table above cap concurrent jobs, hourly heavy jobs, archive submissions, Jina calls and the disk the cache may use. A page can make the bot fetch at most 30 images.
- **Admin:** only the stored key fingerprint is admin, never an address. While none is stored, the bot is claimed with `/initadmin <token>` (the token is in the log, or `ADMIN_INIT_TOKEN`). `set_admin.py` needs a fingerprint to set an admin.
- **Container:** runs as the unprivileged user `app` (uid 10001) with a read-only root file system, all capabilities dropped, `no-new-privileges`, and a pinned SHA-256 for the monolith binary. The entrypoint starts as root only to `chown` `./data` and `./webpreview` to uid 10001 on the first start after an upgrade (a one-time change of the owner of those host directories), then drops privileges. Both directories and the files in them are readable by that user only (modes 0700 / 0600, set at every start); a backup job on the host has to run as root or as uid 10001.
- `/archive` keeps the page's own JavaScript on purpose (`ARCHIVE_JAVASCRIPT=false` removes it). Archives carry a Content-Security-Policy that stops their pictures, styles, scripts, frames and requests from loading from the internet when opened, and connection hints (`preconnect`, `dns-prefetch`, `prefetch`) are taken out (`ARCHIVE_ISOLATE`). This does not stop a script or a link from leaving the page or contacting a server, so open archives only if you trust them as much as the page.

## Commands

- `/preview <url>` — Save page in highly compressed reader-mode format (using Mozilla's Readability).
- `/webxdc <url>` — Save page as a WebXDC app 📱 (`.xdc` ZIP containing `index.html`, `manifest.toml`, `icon.png`).
- `/archive <url>` — Save page as a full monolith-based dynamic archive (with JS enabled, optimized images). *(Note: `/previewjs` is also supported as an alias to `/archive`)*
- `/tldr [url]` — Generate AI summary (TL;DR) ⚡ for an article, text, or voice/audio message (supports replies and dynamic `/tldr_[hash]` links). Commands are case-insensitive (e.g. `/tldr` or `/TLDR`).
- `/ai [text]` — Ask AI a question, analyze a topic, explain an article, inspect/describe photos, or transcribe and query voice notes and audio recordings 🤖🖼️🎙️. Commands are case-insensitive (e.g. `/ai` or `/AI`). Also works on PDF documents and videos 📑🎬 (up to 14 MB).
- `/google <question>` — Answer from live Google Search results, with up to 3 source links 🔎. Reply `/google` to any message to look it up. Needs `GEMINI_SEARCH_API_KEY`; answers are never cached. The admin sees a cost estimate for `/google` in `/stats` (searches, tokens, search queries and an approximate dollar amount from the logged token counts).
- `/lang [code]` — Set preferred summary language for current chat (e.g. `/lang AUTO` (default), `/lang RU`, `/lang EN`, `/lang DE`).
- `/download <url>` — Download file directly and send as attachment (supported for PDF, office documents, text files).
- `/keep <url>` — Asynchronously save webpage to [KaraKeep](https://karakeep.app/) (admin private notification), [Web Archive](https://web.archive.org/) (120s timeout), [Archive.today](https://archive.today/) (multi-mirror with optional proxy), and [Ghostarchive](https://ghostarchive.org/). Also supports dynamic `/keep_[hash]` links.
- **Emoji reactions** — react to a message with a link: ⚡ TL;DR, 🖥️ preview, 📦 WebXDC, 🏛️ Web Archive (bot answers with a “🏛️ Saved to Web Archive!” reaction), 💾 KaraKeep (admin only, bot answers with a “💾 Saved to KaraKeep!” reaction). 3 or more 👎 on an answer sends the administrator its domain for `/preview_exclude`. React 🗑️ to a bot answer to delete it (the requester or the admin).
- `/stats` — Show generation counters, total traffic size, and disk space (disk space is admin-only).
- `/source` — Show primary and backup source code links 🔌.
- `/donate` — Support project development ❤️.
- `/help` — Show available commands and greeting info.
- `/initadmin <token>` — Claim administrative ownership (private chat only, while there is no administrator).
- `/transports` — Show mail relays: relay used for sending, send queue, incoming status and storage (Admin only).
- `/addtransport` — Add a backup mail relay (Admin only, private 1:1 chat only).
- `/rmtransport <addr>` — Remove a mail relay (Admin only).
- `/invidious_add <domain/url>` — Register a custom Invidious instance domain (Admin only).
- `/invidious_rm <domain/url>` — Deregister an Invidious instance domain (Admin only). *(Note: `/invidious_remove` is also supported as an alias)*
- `/invidious_list` — List registered Invidious instance domains (Admin only).
- `/jina <api_key>` — Check Jina AI API key remaining token balance (Admin only; defaults to env-configured key if `<api_key>` is omitted).
- `/keep <url>` — Save URL to KaraKeep (admin), Web Archive, and Archive.today fallback (Admin command and preview button; also supports quote replies).
- `/webpreview [on|off]` — Enable or disable automatic link previews in the current chat. Defaults to enabled; accepts `on`/`off`, `1`/`0`, or `true`/`false`.

Relay selection and failover are handled by the Delta Chat core (2.61+): it keeps sending through the relay that last worked and moves to the next one only if it cannot connect, so the relay used for sending can differ from the account's main address. `/transports` shows which relay that is, the core's send queue, and per relay the incoming status, the last received message and mailbox storage. The former `/setprimary` and `/resilient` commands are deprecated and only reply with this explanation.

### Target-Specific Commands in Group Chats

In group chats where multiple bots are present, you can address this bot specifically to prevent other bots from responding. Append the `@web` or `@wp` suffix to any command, for example:
- `/help@web` or `/help@wp`
- `/stats@web` or `/stats@wp`

A plain `/help` sent in a group chat is answered in a private 1:1 chat with the sender, so several bots don't flood the group with help texts. Use `/help@web` to show the help in the group itself.

## Admin Management

Admin functions can be performed directly through chat commands, or managed via the server CLI:

### Set Administrator

```bash
docker compose exec -u app webpreview_bot python set_admin.py
```

### Transport (Mail Relay) CLI Initialization

Although we recommend using `/addtransport` in chat, you can also add a backup relay via the command line:

1. Stop the bot: `docker compose stop webpreview_bot`
2. Add relay: `docker compose run --rm webpreview_bot python bot.py init transport backup-email@example.com password`
3. Start the bot: `docker compose up -d`

## Development & Testing

Build inputs are pinned: the base image by digest (`Dockerfile`), the workflow actions by commit, and every Python package with its hash in `requirements.txt`. To change a dependency, edit `requirements.in` and regenerate:

```bash
uv pip compile --universal --python-version 3.11 --generate-hashes --no-strip-extras requirements.in -o requirements.txt
```

Add `--upgrade` to move everything to the newest allowed versions. New releases of packages and of the base image are no longer picked up by a rebuild alone.

The repository ships with a comprehensive `tests/` directory with `unittest` suites:

| File | What it covers |
|---|---|
| `tests/test_database.py` | Config roundtrip, admin fingerprinting, buffered transport statistics, and 30-day record retention pruning |
| `tests/test_transport_commands.py` | Transport commands, private chat enforcement for `/addtransport` and `/initadmin`, deprecated `/resilient` and `/setprimary`, and error sanitization |
| `tests/test_url_validation.py` | `_is_internal_or_invalid_url` – valid domains, private IPs, DNS resolution/rebinding SSRF protection, and `SafeRedirectHandler` |
| `tests/test_google_maps.py` | `_is_google_maps_url`, `_parse_google_maps_url`, geocoder fallback – Google Maps link previews |
| `tests/test_instagram_parser.py` | `_is_instagram_url`, `_fetch_instagram_og_data` – OGInstagram parsing, alt text, direct media fallback |
| `tests/test_xposts.py` | X/Twitter posts through the FxEmbed API: link forms, cards from real API answers, hostile text and picture addresses, one API request per post, fallback, disabled setting, own instance on a private address |
| `tests/test_telegram_parser.py` | `_is_telegram_url`, `_fetch_telegram_og_data` – static preview parsing, truncation, newlines |
| `tests/test_invidious.py` | `_extract_youtube_id_from_invidious`, `_clean_domain`, Invidious database helpers |
| `tests/test_proxy_and_jina.py` | Proxy routing, Jina headers, `_is_valid_image_url` (skipping `blob:`, `data:`, localhost, internal IPs, SVGs), octet-stream logic, cache saving, OG fallback |
| `tests/test_webpreview.py` | `/webpreview` command, DB status checks, and `on_new_message` auto-preview toggling |
| `tests/test_image_compression.py` | Animated GIF / WebP frame iteration, animation preservation, and image resizing |
| `tests/test_netsafe.py` | Blocked address ranges (private, loopback, link-local, CGNAT, IPv6 forms), fail-closed DNS, connections pinned to the validated address (DNS rebinding), response byte caps and total deadline, the local filtering proxy for monolith (CONNECT, plain GET, upstream proxy credentials, byte budget) |
| `tests/test_audit_fixes.py` | Security and load audit of 2.32.6: direct image links on a worker, image bombs, concurrency and hourly budgets, disk cap, image fetch cap, Jina budgets, admin check by fingerprint, HTML/WebXDC escaping, URL-hash collisions, RPC and database counts per message, per-chat settings authorization, table pruning, container hardening, caption injection |
| `tests/load_measure.py` | Not a test: before/after counts (RPC calls, database connections, DNS and network calls on the event thread, CPU) for 1,000 link messages; run it in two checkouts to compare |
| `tests/test_auto_account.py` | Automatic account creation on `serve` without a configured account (mocked RPC) |

To run locally (inside the virtualenv):

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

CI runs automatically on every push and pull-request via GitHub Actions (`.github/workflows/tests.yml`).

### Releasing

Merge into `main`, then tag the merge commit: `git tag -a vX.Y.Z -m "..." <commit> && git push origin vX.Y.Z`. Pushing the tag runs `.github/workflows/release.yml`: it checks that `VERSION` in `bot.py` matches the tag, publishes the GitHub release with that version's `CHANGELOG.md` section, and sends the ntfy notification and the Home Assistant add-on sync. The server's `update.sh` deploys only tagged releases.


## Support & Development

If you find this bot useful, consider supporting its development:

- **Git Repository:** [mrgluek/deltachat_webpreview](https://github.com/mrgluek/deltachat_webpreview)
- **Forgejo Mirror:** [gluek/deltachat_webpreview](https://git.gluek.info/gluek/deltachat_webpreview)
- **Donations:** Use the `/donate` command in Delta Chat.

## License

MIT, see [LICENSE](LICENSE).
