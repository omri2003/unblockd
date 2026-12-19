---
paths: unblockd/media.py
---
# Media
Images on tickets: screenshots a worker uploads as review evidence (before / after pairs in `complete(evidence=)`). Every rule lives here (type by magic bytes, SVG refused, size caps from board settings, `<label>.<sha16>.<type>` names, WebP with Pillow); the connector only stores bytes. Default `media: "runtime"` keeps them out of git; `"repo"` commits them under `tickets/media/<ID>/`.

## Connections
- [store](store.md) — media takes `store._valid`, `store.get` (the ticket must exist), the caps `image_max_mb` / `ticket_media_mb` from `store.config`, and writes under `store._locked`, logging one `image` event and keeping a live claim alive (media.py:169-213, 253-265); Store resolves evidence names with `media.NAME_RE` and `media.resolve` inside complete (store.py:826-836)
- [Files](files.md) — bytes go through the connector's `media_list` / `media_put` / `media_get` / `media_delete` only (media.py:200, 208, 244, 261; files.py:405-409), and the cap is counted again under the lock so two uploads at once count each other (media.py:200); refusals are `errors.TicketError` and an unknown image `errors.NotFound` (media.py:32, 155-166), the types every front door turns into 400 / 404
- [web](web.md) — `tickets/<id>/media` routes call `media.listing` / `resolve` + `read` / `add` / `remove` (web.py:281-294); an image is served by `Handler._image` with its own type, nosniff and a sandbox CSP (web.py:308-324), never as a page
- [mcp-server](mcp-server.md) — `attach_image`, `list_images`, `get_image` and `detach_image` call `media.add` / `listing` / `resolve` + `read` / `remove` (mcp_server.py:722-750); `complete(evidence=)` with `before_data` / `after_data` uploads them with `media.add` first (mcp_server.py:608-621)
- [CLI](cli.md) — `attach-image`, `images`, `image` and `detach-image` call `media.*` locally, or the matching `Remote` method over REST (cli.py:675-685)
