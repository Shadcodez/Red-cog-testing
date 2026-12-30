# GitHubMonitor

Red-DiscordBot cog. Point it at a GitHub project and it keeps a Discord forum post (and, if you want, a normal channel) in step with new releases.

Early testing build. Expect rough edges.

## Install

```
[p]load downloader
[p]repo add red-cog-testing https://github.com/Shadcodez/Red-cog-testing
[p]cog install red-cog-testing githubmonitor
[p]load githubmonitor
```

`[p]` is your prefix.

The cog needs **Red 3.5.0+**. It does not need a privileged intent. It does need **Send Messages**, **Embed Links**, and permission to create posts in the forum you pick.

## Who can use it

Day-to-day commands (`add`, channels, delivery, `post`, `test`) allow:

- Red's mod role, or anyone with **Manage Guild**
- The extra staff role from `[p]ghmon set staffrole`
- Anyone an admin allows with the **Permissions** cog

Those commands are not owner-only, so Permissions rules work:

```
[p]permissions addserverrule allow githubmonitor @Release Staff
[p]permissions addserverrule deny githubmonitor #general
```

An explicit deny still wins over the staff role. The staff role does **not** unlock admin commands.

Admin commands (server token, template, filters, choosing the staff role) need the admin role or **Manage Guild**, unless a Permissions allow rule says otherwise.

Bot-owner commands under `[p]ghmon owner` cannot be opened up by the Permissions cog.

Anyone can ask for a repository to be watched. That does not add it.

```
[p]ghmon set requestchannel #staff-feed
[p]requestwatch owner/repo
```

The request is posted in that channel with ✅ and ❌. A mod, someone with Manage Guild, or the staff role can react. ✅ adds the repo to the current monitor. ❌ drops the request. The person who asked is not told which one happened. The bot needs **Add Reactions**, **Read Message History**, and **Manage Messages** in that channel.

## GitHub token

A token is optional. Public repositories work without one. You need one only when a repository is private, or when you watch enough projects to pass GitHub's anonymous limit (about 60 requests an hour from the bot's address). A read token raises that to 5,000 an hour.

`[p]ghmon token` posts this same guide with Red's help, in the channel.

### What to create

Use a **fine-grained personal access token**. Do not use a classic token.

1. Open <https://github.com/settings/personal-access-tokens/new>
2. Resource owner: your user, or the organization that owns the repositories.
3. Repository access: **Only select repositories**. Pick only the ones this bot should read.
4. Permissions: **Contents = Read-only**. Leave every other permission on **No access**. Contents read is what lets the bot fetch releases.
5. Set an expiration.

### What the bot can do with it

This cog sends the token only to `api.github.com`, and only to read the repository and its release list. It does not push code, open issues, edit files, or delete anything.

### Risk

The token is still a credential. It is stored in Red's config on the machine running the bot. Anyone who can read those files can use the token for **whatever you granted**, not only for what this cog calls. That is why write access stays off. If the bot host is shared or you stop using the cog, revoke the token on GitHub.

A classic token with the `repo` scope is the wrong kind. That scope can edit private repositories, not just read releases. `public_repo` can also change public repositories. Neither is read-only.

The bot asks for the token in a DM and then deletes your reply, so it is not posted in the server. Do not paste it into a channel anyway.

| Command | Who | What |
| --- | --- | --- |
| `[p]ghmon token` | Mod | Show this guide in the channel |
| `[p]ghmon token set` | Admin | DM prompt for this server's token |
| `[p]ghmon token clear` | Admin | Remove this server's token |
| `[p]ghmon owner token` | Bot owner | DM prompt for the token every server falls back to |
| `[p]ghmon owner tokenclear` | Bot owner | Remove that shared token |
| `[p]ghmon owner settings` | Bot owner | Shared token (masked) and poll interval |
| `[p]ghaccount link <username>` | Anyone | So you can add `@me/repo` |
| `[p]ghaccount token` | Anyone | Your own read token, used only for repositories you add |
| `[p]ghaccount forget` | Anyone | Delete your login and token |

`[p]mydata forgetme` deletes the calling user's login, personal token, and the "added by" mark on projects. It does not delete the server token or the shared token.

## Setup

```
[p]ghmon forum set #releases
[p]ghmon forum tag Announcements
[p]ghmon channel set #changelog
[p]ghmon channel toggle on
[p]ghmon set delivery both
[p]ghmon add Cog-Creators/Red-DiscordBot announce: yes
```

`announce: yes` posts the release that already exists. Without it, old releases are marked seen and only future ones are posted.

`[p]ghmon` opens Red's help menu in the channel. `[p]ghmon settings` shows the current setup. Groups such as `forum`, `channel`, `set`, `token`, `filter`, `project`, and `owner` open their own help in the channel too.

## Where posts go

`[p]ghmon set delivery` is `forum`, `channel`, or `both`.

Choosing `channel` or `both` turns the regular channel on. `[p]ghmon channel toggle` is the switch if you want the channel quiet without forgetting which channel it is.

### Forum

Adding a project creates one forum post for that project. Later releases update that same post. They do not open another one unless the mode is `newpost`.

`owner/repo` and a GitHub link are the same project. `https://github.com/owner/repo/releases` works. The bot does not read the web page. It uses GitHub's release list for that repository, and the summary on each release (the notes block) is what gets posted.

| Mode | Command | What a new release does |
| --- | --- | --- |
| `edit` (default) | `[p]ghmon forum mode edit` | Rewrites that project's forum post with the new release and its summary. A short note is still sent in the same post so people see activity |
| `thread` | `[p]ghmon forum mode thread` | Adds a message in that same post instead of rewriting it |
| `newpost` | `[p]ghmon forum mode newpost` | Opens a new forum post per release and links it from the project post |

Forum posts are always embeds. If the forum requires a tag, set one with `[p]ghmon forum tag` before adding projects.

### Regular channel

`[p]ghmon channel embeds` toggles embeds for that channel only.

Embeds on:

```
There's a new release for [owner/repo](release url)
```

plus an embed whose description is the changelog.

Embeds off, the default template:

```
There's a new release for [owner/repo](release url)
**tag** — title
Changelog:
...
```

Change that text with `[p]ghmon set template`. Placeholders: `{name}` `{owner}` `{repo}` `{url}` `{project_url}` `{tag}` `{title}` `{changelog}` `{author}`. `[p]ghmon set template reset` restores the default.

Changelog text cannot ping `@everyone` or `@here`. Only the role set with `[p]ghmon set pingrole` is mentioned, and only on one destination so `both` does not double-ping.

## Per project

| Command | What |
| --- | --- |
| `[p]ghmon add <owner/repo or url>` | Start watching. Flags: `announce: yes`, `prerelease: yes` |
| `[p]ghmon remove <repo> deletepost: yes` | Stop. The forum post stays unless you pass that flag |
| `[p]ghmon list` / `show` | What is watched, last tag, last error |
| `[p]ghmon pause` / `resume` | Stop or start posts without deleting the project |
| `[p]ghmon check [repo]` | Poll now |
| `[p]ghmon post <repo>` | Post the latest release again |
| `[p]ghmon test <repo>` | Delivery test. Does not change "already seen" |
| `[p]ghmon repair <repo>` | Recreate a missing forum post |
| `[p]ghmon project delivery <repo> <forum\|channel\|both\|inherit>` | Override the destination |
| `[p]ghmon project mode <repo> <thread\|edit\|newpost\|inherit>` | Override the forum mode |
| `[p]ghmon project embeds <repo> <on\|off\|inherit>` | Override channel embeds |
| `[p]ghmon project forum` / `project channel` | Send one project somewhere else |

`@me/repo` uses the login from `[p]ghaccount link`.

## Other controls

| Command | What |
| --- | --- |
| `[p]ghmon set prerelease` | Also post GitHub pre-releases. Drafts are never posted |
| `[p]ghmon set pingrole [role]` | Mention a role. Omit to clear. Cannot be @everyone |
| `[p]ghmon set staffrole [role]` | Extra role for mod-level commands and for approving watch requests |
| `[p]ghmon set requestchannel [#channel]` | Where `[p]requestwatch` posts. Omit the channel to clear it |
| `[p]requestwatch <owner/repo or url>` | Anyone can ask. Staff use ✅ or ❌. The requester is not told the result |
| `[p]ghmon set color [colour]` | Embed colour. Omit to use the bot default |
| `[p]ghmon set limit <100-3500>` | How much changelog to include |
| `[p]ghmon settings` | Current delivery, channels, roles, and token state |
| `[p]ghmon filter show` | List ignore or require words. `add`, `remove`, and `clear` change them |
| `[p]ghmon owner interval <time>` | How often to check GitHub. Default `1d`. Examples: `12h`, `30m`, `86400`. Minimum 1 minute, maximum 7 days |

The first time a project is added, releases already on GitHub are marked seen. If the bot was offline and several releases piled up, it posts the newest three and skips the older ones so a channel is not flooded. Turning pre-releases or a filter on later does not replay old tags.

Conditional requests (`ETag`) are stored per project so an unchanged repo does not re-download the body.

## Data

Server settings, projects, and optional tokens live in Red's config. There is no extra database. `[p]mydata forgetme` removes the calling user's GitHub login, personal token, and attribution on projects they added. If a private repo depended on their token, later checks fall back to the server or shared token.
