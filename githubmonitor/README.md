# GitHubMonitor

Premium Red-DiscordBot cog. Point it at a GitHub project and it keeps a Discord forum post (and, if you want, a normal channel) in step with new releases.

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

## Premium

Posting is locked until the server has premium. Watching settings can still be prepared before that.

| Command | Who | What |
| --- | --- | --- |
| `[p]ghmon premium` | Mod | Show this server's premium state |
| `[p]ghmon activate <key>` | Admin | Redeem a key |
| `[p]ghmon owner grant [server id] [days]` | Bot owner | Grant premium. No days means it does not expire |
| `[p]ghmon owner revoke [server id]` | Bot owner | Remove premium. Projects stay saved |
| `[p]ghmon owner key [days] [note]` | Bot owner | Create a one-server key and DM it |
| `[p]ghmon owner revokekey <key>` | Bot owner | Delete a key |
| `[p]ghmon owner keys` | Bot owner | List keys |
| `[p]ghmon owner premiumrequired <yes/no>` | Bot owner | Turn the gate off for your own testing |

Bot owners bypass the premium check when they run commands. The background poll does not, unless the gate is off.

## Who can use it

Day-to-day commands (`add`, channels, delivery, `post`, `test`) allow:

- Red's mod role, or anyone with **Manage Guild**
- The extra staff role from `[p]ghmon staffrole`
- Anyone an admin allows with the **Permissions** cog

Those commands are not owner-only, so Permissions rules work:

```
[p]permissions addserverrule allow githubmonitor @Release Staff
[p]permissions addserverrule deny githubmonitor #general
```

An explicit deny still wins over the staff role. The staff role does **not** unlock admin commands.

Admin commands (server token, template, filters, redeeming a key, choosing the staff role) need the admin role or **Manage Guild**, unless a Permissions allow rule says otherwise.

Bot-owner commands under `[p]ghmon owner` cannot be opened up by the Permissions cog.

## GitHub access

Public repositories work with no token. GitHub's anonymous limit is low, so a token is worth setting if you watch more than a couple of projects.

There is no OAuth popup. Linking is a username plus an optional personal access token, which is the approach that works inside Red without a website.

| Command | Who | What |
| --- | --- | --- |
| `[p]ghmon owner token` | Bot owner | DM prompt for the token every server falls back to |
| `[p]ghmon owner tokenclear` | Bot owner | Remove that token |
| `[p]ghmon guildtoken` | Admin | DM prompt for this server's token |
| `[p]ghmon guildtoken clear` | Admin | Remove it |
| `[p]ghaccount link <username>` | Anyone | So you can add `@me/repo` |
| `[p]ghaccount token` | Anyone | DM prompt for a personal token, used when a private repo is invisible to the server token |
| `[p]ghaccount forget` | Anyone | Delete your login and token |

Tokens are never typed into the command itself. Paste one only in the DM the bot opens, which it then deletes. They are stored in Red's config. `[p]mydata forgetme` deletes the calling user's link, token, and the "added by" mark on projects.

A fine-grained token needs read access to the repositories you watch. Classic `public_repo` is enough for public projects.

## Setup

```
[p]ghmon forum #releases
[p]ghmon forum tag Announcements
[p]ghmon channel #changelog
[p]ghmon channel toggle on
[p]ghmon delivery both
[p]ghmon add Cog-Creators/Red-DiscordBot announce: yes
```

`announce: yes` posts the release that already exists. Without it, old releases are marked seen and only future ones are posted.

`[p]ghmon` shows the current setup.

## Where posts go

`[p]ghmon delivery` is `forum`, `channel`, or `both`.

Choosing `channel` or `both` turns the regular channel on. `[p]ghmon channel toggle` is the switch if you want the channel quiet without forgetting which channel it is.

### Forum

Adding a project creates one forum post for that project.

| Mode | Command | What a new release does |
| --- | --- | --- |
| `thread` (default) | `[p]ghmon forummode thread` | A new message in that same thread |
| `edit` | `[p]ghmon forummode edit` | Updates the original post, and still sends a message so people are notified |
| `newpost` | `[p]ghmon forummode newpost` | Opens a new forum post per release and links it from the project thread |

Forum posts are always embeds. If the forum requires a tag, set one with `[p]ghmon forum tag` before adding projects.

### Regular channel

`[p]ghmon embeds` toggles embeds for that channel only.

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

Change that text with `[p]ghmon template`. Placeholders: `{name}` `{owner}` `{repo}` `{url}` `{project_url}` `{tag}` `{title}` `{changelog}` `{author}`. `[p]ghmon template reset` restores the default.

Changelog text cannot ping `@everyone` or `@here`. Only the role set with `[p]ghmon pingrole` is mentioned, and only on one destination so `both` does not double-ping.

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
| `[p]ghmon projectdelivery <repo> <forum\|channel\|both\|inherit>` | Override the destination |
| `[p]ghmon projectmode <repo> <thread\|edit\|newpost\|inherit>` | Override the forum mode |
| `[p]ghmon projectembeds <repo> <on\|off\|inherit>` | Override channel embeds |
| `[p]ghmon projectforum` / `projectchannel` | Send one project somewhere else |

`@me/repo` uses the login from `[p]ghaccount link`.

## Other controls

| Command | What |
| --- | --- |
| `[p]ghmon prerelease` | Also post GitHub pre-releases. Drafts are never posted |
| `[p]ghmon pingrole [role]` | Mention a role. Omit to clear. Cannot be @everyone |
| `[p]ghmon staffrole [role]` | Extra role for mod-level commands |
| `[p]ghmon color [colour]` | Embed colour. Omit to use the bot default |
| `[p]ghmon limit <100-3500>` | How much changelog to include |
| `[p]ghmon filter` | Ignore or require words in the tag and title |
| `[p]ghmon owner interval <seconds>` | Poll speed. Default 180. Minimum 60 |

The first time a project is added, releases already on GitHub are marked seen. If the bot was offline and several releases piled up, it posts the newest three and skips the older ones so a channel is not flooded. Turning pre-releases or a filter on later does not replay old tags.

Conditional requests (`ETag`) are stored per project so an unchanged repo does not re-download the body.

## Data

Server settings, projects, license keys, and optional tokens live in Red's config. There is no extra database. `[p]mydata forgetme` removes the calling user's GitHub login, personal token, and attribution on projects they added. If a private repo depended on their token, later checks fall back to the server or shared token.
