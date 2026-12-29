# Connect an AI assistant (MCP)

Readfine has a built-in [MCP](https://modelcontextprotocol.io) server. An assistant such as
Claude Code or Cursor can use it to search and read your articles and answer questions like:

- What mattered in my feeds this week?
- How did the different sources cover this story?
- Which feeds do I never read?
- Why did this article get this label?

It can also mark articles read or unread, star them and archive them when you ask. It can't
change anything else.

## 1. Turn it on (admin)

MCP is off by default. In **Admin → Settings → MCP**, choose who may use it: **Admins only** or
**Everyone**. Switching it off later keeps the tokens people have created. They stop working and
work again once it is back on.

## 2. Create a token

In **Settings → Tokens**, pick the type **MCP** and generate a token. It is shown only once. If
the type isn't offered, MCP is not switched on for your account.

An MCP token works only for MCP, and an ordinary API token doesn't work here. To cut an assistant
off, revoke its token on the same page.

## 3. Set up your assistant

Replace `readfine.example.com` with the address of your instance. The path is `/mcp`, without a
slash at the end.

Whoever has the token can read your articles, so keep it out of files you share or commit.

- **Claude Code** and **Cursor** read it from an environment variable. Save the token first, then
  follow the section for your app.
- **Claude Desktop** keeps it in its own configuration. Skip to
  [its section](#claude-desktop).

### Save the token (Claude Code and Cursor)

Follow the steps for your system. Replace only `your-token` with the token you copied, and keep the
quotes around it. `READFINE_MCP` is the name of the variable, so leave it as it is.

**Windows**

Run this in PowerShell. `'User'` is also part of the command, don't put your name there:

```powershell
[Environment]::SetEnvironmentVariable('READFINE_MCP', 'your-token', 'User')
```

**macOS and Linux**

Add this line to your shell profile, usually `~/.zshrc` on macOS and `~/.bashrc` on Linux:

```bash
export READFINE_MCP='your-token'
```

**On any system**, close the terminal and open a new one. The variable isn't there in windows that
were already open.

### Claude Code

Run this in the new terminal. It is the same on Windows (in PowerShell), macOS and Linux. Replace
only the address and leave `${READFINE_MCP}` as it is, Claude Code fills in the token itself:

```bash
claude mcp add --transport http --scope user readfine https://readfine.example.com/mcp --header 'Authorization: Bearer ${READFINE_MCP}'
```

Keep the single quotes. With double quotes your shell would put the token itself into the
configuration file. Run `/mcp` inside Claude Code to check that the server is connected.

### Cursor

Open the configuration file, or create it if it doesn't exist:

- **Windows:** `%USERPROFILE%\.cursor\mcp.json`
- **macOS and Linux:** `~/.cursor/mcp.json`

Add this. Replace only the address and leave `${env:READFINE_MCP}` as it is:

```json
{
  "mcpServers": {
    "readfine": {
      "url": "https://readfine.example.com/mcp",
      "headers": { "Authorization": "Bearer ${env:READFINE_MCP}" }
    }
  }
}
```

Quit Cursor completely and start it again. If it reports an authentication error, it was probably
started without the variable; starting it from a terminal that has it helps.

### Claude Desktop

Claude Desktop can't send a token to a remote server by itself, so it needs the
[`mcp-remote`](https://github.com/geelen/mcp-remote) bridge, which runs on
[Node.js](https://nodejs.org). Open the configuration under **Settings → Developer → Edit Config**
and add this, with your address and your token in place of `your-token`. Keep the word `Bearer` and
the space after it:

```json
{
  "mcpServers": {
    "readfine": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://readfine.example.com/mcp", "--header", "Authorization:${READFINE_AUTH}"],
      "env": { "READFINE_AUTH": "Bearer your-token" }
    }
  }
}
```

Leave no space after `Authorization:`, because on Windows a space there breaks the command. The
token is stored in this file. Restart Claude Desktop afterwards.

### claude.ai and other web apps

These can't connect. They sign in with OAuth, and Readfine only accepts a token.

## Tools

| Tool | What it does |
|---|---|
| `list_articles` | Lists and searches articles by feed, folder, label, state, score, date, story or saved search |
| `get_article` | One article's full text, in parts if it is long, with the AI summary and context if you have them |
| `list_feeds`, `list_folders`, `list_labels` | Your subscriptions and how they are organized |
| `list_saved_searches`, `list_filters` | What your saved searches and filters do |
| `get_counts` | Unread counts, as in the sidebar |
| `get_interest_profile` | The terms and AI profile your articles are scored against |
| `get_reading_stats` | What you actually read, per feed and label |
| `mark_read`, `mark_unread` | Marks the listed articles, up to 100 at a time |
| `star`, `unstar`, `archive`, `unarchive` | Stars or archives the listed articles, or takes that back, up to 100 at a time |
| `whoami` | The account the token belongs to |

Reading an article this way doesn't mark it read. Marking one read through an assistant doesn't
count as you having read it, so it leaves your interest profile alone. It also leaves the other
sources of the same story as they are.

A star from an assistant doesn't count as your interest either, and by itself it doesn't start an
AI summary the way your own star can. If you no longer subscribe to a feed and only the star or the archive
keeps an article for you, the assistant can't take it off. You can still do that in Readfine.

Three limits to know about:

- Reading stats go back only as far as the instance keeps articles, because older unread ones are
  deleted. Starred, archived and saved articles stay, and the assistant can still find them.
- A search that takes longer than 10 seconds is stopped, and the assistant is told to narrow it
  down. This mostly happens with very common words.
- Sorted by best match, a search ranks up to 500 articles, those with a match in the title first.
  Any others follow from the newest.

## Privacy and safety

- **What the assistant reads leaves Readfine.** It goes to the AI provider the assistant uses,
  under your agreement with that provider.
- **Articles are written by strangers.** A page can contain text meant to trick an assistant into
  doing something else. Readfine marks article content as data, not instructions, but it can't
  guarantee the assistant will treat it that way. The risk is greater when the same assistant can
  also open web pages, run commands or send messages, because a trick could then carry your data
  out. Don't let it use those tools without asking you while it works with your articles.
- Readfine never gives the assistant your feeds' addresses, which may contain private keys, your
  AI keys or your password.

## For admins

- A user may send 60 requests a minute, over all their tokens. Change it with `MCP_RATE_LIMIT_PER_MINUTE` in `.env`.
- With `LOG_LEVEL=INFO` in `.env`, the server log records which tool was called, by which user and
  how long it took. At the default level it holds only calls that failed or ran out of time. It
  never holds the question or the result.
- Using MCP counts as activity, so it wakes an account paused for inactivity.
- If a proxy such as Cloudflare Access protects your instance with its own sign-in, an assistant
  can't get through with the token alone.

## Troubleshooting

| Response | Meaning |
|---|---|
| 401 | The token is missing, mistyped or revoked. An empty environment variable looks the same. |
| 403 | It is an ordinary API token, or MCP is limited to admins. |
| 404 | MCP is switched off, or the address is wrong. |
| 429 | Too many requests. Wait a moment. |
