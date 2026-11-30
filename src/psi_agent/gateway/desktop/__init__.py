"""The desktop-specific layer -- tray, webview, local login, Windows drive letters, SPA static assets.

Every module here **knows about desktop concepts**: `pystray` / `pywebview` /
`PIL`, Windows drive letters, the local credential keychain, browser origins.
None of them is of any use inside a server container, so they should not be
installed in the same layer as the skeleton -- the criterion is "which concepts
does this code know about", not "who calls it right now".

The assembly entry point is this package's
``_routes.register_desktop_routes()``: it attaches this layer's `AttentionHub` /
`UIPrefs` / `WorkspaceManager` / `AuthManager`, along with the `spa-v2` static
asset tree, to the app produced by the skeleton's ``create_core_app()``.
**Dependencies run one way**: this package imports the skeleton, and the
skeleton does not import this package -- this function does not live in
``gateway/server.py`` because the skeleton would then have to reverse-import
symbols from this package just to prepare its arguments (for the checking commands, see the
"dependency direction" section of ``gateway/AGENTS.md``).

`spa-v2/` lives inside this package too: it is the frontend build output for
this surface, and each product surface keeps its own frontend tree.
"""
