# Changelog

## 0.1.9

- Make BlueZ teardown during `--uninstall` rollback-safe: snapshot the active
  drop-in and config before modifying them, roll back and reload/restart
  `bluetooth.service` if restart fails, and delete `main.conf.pre-musegadget`
  only after `bluetooth.service` restarts cleanly.

## 0.1.8

- Write BlueZ configuration (`/etc/bluetooth/main.conf`) and its systemd
  drop-in (`zz-musegadget.conf`) atomically via temp file + `fsync` +
  `os.replace()`, and automatically roll back and restart `bluetooth.service`
  if `daemon-reload` or restart fails. Also restore the BlueZ backup atomically
  on uninstall.

## 0.1.7

- Enforce `MIN_COMPANION_VERSION` (`0.1.7`) in the local bridge's status,
  setup guide, and chat send paths so an outdated or unversioned companion is
  blocked from chat and immediately offered **Run setup** to upgrade, even when
  already paired.
- Cap in-flight `link.invoke` tasks at `MAX_CONCURRENT_INVOKES` (4) instead of
  queueing excess requests, add outbound frame send timeouts, and bound the
  elevated BLE pairing controller's inbox queue to 8 messages / 64 KiB (with
  disconnect on overflow, queue cleanup on disconnect, and oversized unchunked
  write rejection).
- Refuse all HTTP 3xx redirects on the Noise WebSocket and verify the connected
  destination matches the pinned `wss://*.metaaivm.com:443` endpoint before
  running the Noise XX handshake, registration, or chat.
- Re-run **Setup → Run setup** to update the installed companion.

## 0.1.6

- Add an aggregate pending-byte cap to Noise frame reassembly (`8 MiB` across
  all incomplete assemblies, `4 MiB + 64 KiB` per assembly in the companion's
  link session, with monotonic TTL eviction and immediate buffer clearing on
  error), preventing incomplete Noise frames from exhausting the companion's
  memory budget before downstream response checks.
- Re-run **Setup → Run setup** to update the installed companion with these
  limits.

## 0.1.5

- Bound VM lookup and token refresh HTTP bodies to 1 MiB before JSON parsing,
  reject compressed responses, and close redirect/error bodies without draining
  them. Add a 256 MiB systemd service memory cap with swap disabled. Re-run
  **Setup → Run setup** to update the installed companion and service limits.
- Limit incoming companion WebSocket messages to 64 KiB before Noise processing,
  disable compression, and apply receive-queue backpressure. Add real WebSocket
  regression tests for oversized, fragmented, and compressed input.
- Fix first-time pairing: restore the SDK token in the encrypted
  `pairing_confirmed` record, only after local terminal confirmation. Remove the
  ineffective startup refresh that attempted to register it over HTTPS.
- Record a root-only token hint and offer explicit re-pairing when a replacement
  token no longer matches. No token or hint enters the plugin's public status.
- Add per-message delivery states, editable recovery for confirmed failures,
  conservative handling of uncertain delivery, and offline drafting.
- Show working/unread state in the bar and add opt-in, fixed-text reply
  notifications using Omarchy's DND-aware notification service. Notification
  clicks summon Chat rather than toggling an already-open panel closed.
- Add offline pairing-contract regression tests and real Qt 6 chat-state tests,
  including partial streams and multi-monitor read tracking.
- Pin the release version across the manifest, companion package, and bridge
  compat floor with a contract test, and lock the bridge message size below
  the companion's local request limit.
- Share link-safety vectors between the Python and QML suites so the helper's
  `safe_url` and the panel's opener cannot drift; agree on case-insensitive
  schemes, empty and zero-padded ports, and the 253-character host cap, and
  reject IPv6 zone ids and embedded IPv4 on both sides.
- Restyle reply links through a named panel helper and pin the exact anchor
  markup it depends on. Fix the release-checklist `qmllint` invocation to
  resolve the shell's QML modules.
- Add client-side chat threads: up to 20 in-memory threads with auto-titles,
  per-thread drafts, rename/delete, and unread badges. The companion socket
  stays single-turn, so switching, starting, or deleting is paused while
  Muse is replying. Everything stays in memory, cleared on reload.
- Add writer upgrades: Ctrl+Up/Ctrl+Down message recall (plain Up/Down while
  the draft is single-line), a character count against the message limit,
  slash commands (`/new`, `/stop`, `/copy`, `/help`), Ctrl+K to open chats,
  and Ctrl+E emoji.
- Extend rich replies from the helper: fenced code blocks (verbatim, never
  linkified, safe for streaming partials), ordered lists, blockquotes,
  tables, horizontal rules, and strikethrough. All markup is escaped as
  before; QtQuick tests cover threads and the Python suite covers rendering.

### Updating the companion

Updating the plugin alone does not replace the installed companion. Use
**Setup → Run setup** and review the changed-source confirmation. Retry pairing
in the Muse app if setup previously failed with “this gadget doesn't have an
SDK token.” If already paired and replacing a token, run
`sudo musegadget pair --force` in a terminal and confirm there.

The pairing security description has changed: the token is sent to the phone
inside the encrypted pairing confirmation, as required by the upstream SDK.
Local confirmation remains mandatory, but community pairing does not protect
against an active nearby man-in-the-middle. See [SECURITY.md](SECURITY.md#pairing).
