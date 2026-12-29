<!-- Generated from backend/app/content/features.yml by scripts/gen_features.py. Do not edit by hand. -->

# Readfine features

Everything Readfine does, grouped by area. Reading works out of the box; the AI features are an optional layer that runs on your own API key.

## Feeds & subscriptions

_Get content in, from anywhere._

- **RSS & Atom feeds:** Subscribe to any standard feed URL. Before you commit, a test says whether the address works, what the feed is called, and how many articles it holds.
- **Finds the feed for you:** Hand it the address of a site rather than a feed and it looks for the feeds on the page, then offers them by name so you can tell them apart. Where a site declares nothing, the usual addresses are tried anyway, and a YouTube channel address becomes that channel's feed. If there is genuinely no feed, it offers to scrape the page instead.
- **Web-scraping feeds:** Follow sites that have no feed. Point Readfine at a listing page and a CSS selector that matches the article links; with an AI key it can suggest the selector for you.
- **Authenticated feeds:** Subscribe to feeds and scrape pages behind HTTP Basic Auth, in their own fields or written into the address. Either way the credentials are stored encrypted, per feed.
- **Folders:** Group feeds into folders for organizing and for scoping filters. Folders are listed alphabetically, or in an order you arrange yourself in Settings → Feeds.
- **Scheduled background fetching:** New articles are pulled automatically on a schedule, with adaptive per-feed intervals that back off quiet feeds and check busy ones more often. Any feed can be pinned to a fixed interval instead.
- **Feed health:** A feed that stops working says so instead of just going quiet: a red marker in the sidebar, the reason on hover, and a retry button. Sites that rate-limit get backed off automatically, and readable extraction switches itself off for a site that blocks it rather than filling the reader with empty articles.
- **Change a feed's address:** A feed that moves, or whose address needs a fix, can be pointed somewhere else without re-subscribing, so every article and every read state stays where it is. The new address is fetched once before it is saved. On a feed somebody else also follows, the address is the administrator's to change.
- **Shared & private feeds:** On an instance with several accounts, everyone following the same feed shares one fetch, so a site is polled once however many subscribers it has. Mark a feed private and it is kept to your account, with its own fetch and its own copy of the articles.
- **OPML import & export:** Move your subscriptions in and out, including files compatible with Tiny Tiny RSS. A Readfine export can also take your labels, filters, preferences, relevance terms, saved searches and catch-ups along, so moving to another instance keeps your setup.

## Reading experience

_A clean reader that adapts to your screen._

- **Readable extraction:** The full article text is pulled into the reader (`trafilatura`, with `readability-lxml` as a fallback), without the cookie banners and sidebars of the original page.
- **Straight to the source:** Feeds that carry only headlines and links leave nothing to read. Such articles offer the original page as a button, and can open it in a new tab on click if you turn that on.
- **Videos play in the reader:** A YouTube or Vimeo link is saved as the video, with its full description under it. Playing it starts the player in place, and no player is loaded until you press play. The thumbnail is served from your own server, so opening an article never tells the video service your address.
- **Adaptive layout:** Choose a 2- or 3-panel view per screen size, with breakpoints you set yourself.
- **Dedicated mobile layout:** A real small-screen layout with a collapsible sidebar and inline or full-screen article view, not a squeezed-down desktop.
- **Install it as an app:** Put Readfine on a phone's home screen or a desktop, where it opens in its own window with no address bar. On Android it also joins the share sheet, so a link shared from any other app lands in Saved. Needs HTTPS, which browsers require before offering to install anything.
- **Dark mode:** Light, dark, or follow your system preference.
- **Reading typography:** Choose the font family and text size for the reading view.
- **List density:** Compact, comfortable, or summary, set separately for desktop and mobile.
- **Number & date format:** Pick how numbers and dates are written (decimal separator and date order) independently of the interface language, so English can pair with `1 234,56` and `25.06.2026`.
- **Article states:** Mark articles read, star favourites, and archive what you want out of the way.
- **Labels:** Your own colour-coded tags for sorting articles by hand.
- **Mark read on scroll:** Optionally mark articles read as they scroll past. Search results are left alone.
- **Search:** Full-text search across your articles that ignores accents and matches English word forms, with `word*` for word beginnings. Finds Chinese, Japanese, Korean, Thai, Lao, Khmer and Burmese words inside running text too. Filter by feed, folder, status, label, score, publish date, or your starred, saved and archived articles. Open it from anywhere with the `/` shortcut.
- **Keyboard shortcuts:** `j`/`k` through the list, `m` read, `s` star, `v` the original, `Shift+A` everything read, `?` for the rest. The keys are the ones Inoreader and Miniflux use, and the TT-RSS ones work too.
- **Saved searches:** Keep a search in the sidebar with its own count. It runs again each time you open it and reads like a feed, marked read as you scroll. New accounts start with Top picks, the week's best-scored articles. Also in the API.
- **Save by URL:** Paste a link to keep an article that is not in any of your feeds. It goes through the same readable extraction, lands in Saved, and is kept until you remove it. A bookmarklet in Settings saves the page you are on, and the API lets a phone shortcut do the same.
- **Share by link:** Hand a single article to someone with no Readfine account. The link reads without signing in and stays live until you revoke it.

## Scoring & filtering

_Trim the stream down to what matters._

- **Relevance scoring:** Every incoming article is scored against a list of terms you keep, with no AI key. Related word forms match, and so do Chinese, Japanese and Korean terms. Suggestions learned from what you read offer words to add and terms to drop. It matches words rather than meaning, so it is the weaker scorer; with an AI key, labeled articles are also rated by a model. A filter can act on either score, or on the AI one where it exists (for example, mark anything below a threshold as read).
- **Filters:** Match on title, content, author, URL, or relevance score, then automatically add a label, mark read, star, or archive.
- **Regex and AND/OR:** Combine conditions with AND/OR and match with regular expressions (Python syntax) when plain "contains" is not enough.
- **Feed & folder scoping:** Restrict any filter to specific feeds or folders.
- **Retroactive apply:** Run a filter over existing articles, not just new ones.
- **One story, several sources:** Headlines are matched across your feeds, so an event several newsrooms cover under as many addresses is one row saying how many sources filed it. Open the rest in place or from the foot of the article; reading the row finishes the story. Catch me up and briefings fold the same stories and note how many sources filed each one. Optionally, an article that repeats one you have already read is kept out of the list altogether.
- **Duplicates across feeds:** A story that two of your feeds both carry is not put in front of you twice. The first copy stays unread and the later one arrives already marked read, so it is still there if you want it.

## AI (bring your own key)

_Optional AI on your own provider key._

- **Summaries:** A one-tap summary of any article, plus an option to have starred articles summarized automatically.
- **Context:** The summary tells you what an article says; context tells you what you need to know around it. Background, what led up to it, why it matters. You can add a focus for a single article when there is something specific you want filled in.
- **Chat over articles:** Ask questions about an article and get answers grounded in its text.
- **Translated headlines:** Follow a feed in a language you don't read. Turn translation on per feed and its headlines show up in your language, with the original one click away. Summaries and context for it come in your language too, and your filters and relevance terms match the translation.
- **Interest profile:** Describe what you care about, or have the AI draft it from what you read; the model rates articles against it.
- **Profile on a schedule:** Have the profile regenerate itself every 2 or 4 weeks as your reading shifts, with the replaced version one click away.
- **Catch me up:** An on-demand digest of what happened in your feeds over a period and scope you choose.
- **Scheduled briefings:** The same digest on a schedule, delivered to your inbox.
- **Your choice of provider:** Anthropic, OpenAI, or Google Gemini. Keys are per-user, stored encrypted, and used only for your own requests.
- **Your own model, your own endpoint:** Point Readfine at anything that speaks the OpenAI API: Ollama or llama.cpp on your own machine, vLLM, a LiteLLM proxy, a gateway like OpenRouter. A local server needs no key at all, and nothing leaves your network. One endpoint per account, with each slot free to run a different model on it.
- **Your AI assistant, connected:** An MCP server lets an assistant such as Claude Code or Cursor search and read your articles, look at your feeds, filters and reading stats, and mark articles read, star or archive them when you ask. Off until the admin turns it on, and each reader connects with a token of their own. See the [setup guide](https://github.com/jakublibik/readfine/blob/master/docs/mcp.md).
- **Custom prompts & models:** Set a small model for scoring and a main model for summaries, chat, and briefings, each on the provider you pick. The summary and context prompts are editable, and each briefing can carry its own prompt.

## Insights & stats

_See how you actually read._

- **Reading stats:** Your read rate, reading streak, average dwell time, and your single most active day and hour.
- **How much actually came at you:** A month's articles and what became of each one: what a filter took, what was a repeat of a story you had read, what arrived twice under two links, what story grouping folded into one row, and how many rows were left for you to go past. Beside it, the same month cut by relevance score.
- **Scoring calibration:** Check how well AI relevance scores match what you actually read, and surface "missed gems" the AI rated highly but you never opened.
- **AI usage & cost:** An estimate of your AI spend per provider over time.

## Accounts & administration

_Multi-user, with the operator controls to match._

- **Per-user accounts:** Every account has its own feeds, filters, labels, and preferences.
- **Your account is yours to manage:** Change your name, password, or email address (a new address is confirmed before it takes effect), and close the account whenever you want. Deleting it takes your feeds, articles, filters and keys with it, right away and for good.
- **Admin panel:** Manage users and instance-wide settings.
- **Invite-only registration:** Keep sign-ups closed and hand out invitation links instead. Each one works once, can be tied to a specific address, can expire on a date you set, and can be revoked before anyone uses it.
- **Email (SMTP):** Address verification, password reset, and briefing delivery.
- **Public page traffic:** Optional visitor counts for the pages anyone can reach, shown in the admin panel. No analytics service, no cookie, no stored IP address: the database holds counts per hour and per day, plus the domain each new account came from, shown by source under the registration funnel. Signed-in traffic is left out.
- **Retention & purge:** Tiered retention rules that purge old articles automatically.
- **API tokens:** A JSON API authenticated with JWT tokens, for scripts and integrations.

## Privacy & self-hosting

_Self-hosted and fully open source._

- **Self-hosted:** Runs on your own server with Docker; your data stays with you.
- **Open source:** AGPL-3.0 licensed, so you can read and modify every line.
- **Encrypted key storage:** AI keys and other secrets are stored encrypted at rest.
- **SSRF protection:** Feed and scrape fetches are guarded against server-side request forgery.
- **Hosted option:** Prefer not to self-host? Use the hosted instance at [readfine.app](https://readfine.app).
