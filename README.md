# crenyaMCP for Frappe and ERPNext (frappe_mcp)

Version 0.12.1 · Frappe v15 and v16 · MIT

An [MCP](https://modelcontextprotocol.io) server for Frappe and ERPNext. Each person signs in with their own ERPNext login and works as themselves, so roles, user permissions and field permissions apply exactly as in the desk. The site's administrator decides what is allowed in **MCP Settings**.

Use it with the [crenyaMCP app](https://mcp.crenya.com/) (Mac, Windows, Linux, iPhone, Android) or any MCP client.

- **Every app, including your own:** a map of each installed app from the site itself, guides for Frappe's apps, and hooks for developers to add tools.
- **Read:** search, counts, totals by period and by line item, ERPNext reports, and business summaries.
- **Write (off by default):** drafts, submit, cancel, amend and form actions, with Drafts Only mode, amount limits, blocked DocTypes and an audit log.
- **Administration (off by default):** chosen roles can manage users, permissions, customisation and settings.

## Install

```bash
bench get-app https://github.com/crenya/frappe_mcp
bench --site <site> install-app frappe_mcp
```

On Frappe Cloud, add the app from this repository to your bench, deploy, then install it on the site.

The MCP endpoint is `https://<your-site>/api/method/frappe_mcp.api.mcp`, with OAuth sign-in.

## Documentation

Setup, MCP Settings, clients, security and troubleshooting: **https://mcp.crenya.com/docs/**

Privacy: https://mcp.crenya.com/privacy/ · Support: info@crenya.com

## License

MIT
