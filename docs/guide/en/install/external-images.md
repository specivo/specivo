---
description: External images in Specivo — why images stored on other sites are blocked by default, how readers see them, and how an administrator allows images from named sites.
---

# External images

Issues, comments, wiki pages and meeting notes are written in Markdown, and Markdown can show an
image that is stored on another site:

```markdown
![Login screen](https://images.example.com/shots/login.png)
```

When a browser loads an image like this, the other site learns the reader's IP address, browser
and the time they opened the page. An image can be used as a tracking pixel this way. So by
default Specivo does not load images from other sites, and readers' data stays off third-party
servers.

Images uploaded to Specivo as [attachments](../issues/attachments.md) are not affected. They
always show.

## What readers see

Specivo shows a link where the blocked image would be. The link shows the image's alt text and
*External image from images.example.com, blocked by your administrator*. Clicking it opens the
image in a new tab, without telling that site which page the link was on. Each reader decides
whether to contact the other site.

An image that is already inside a link (a status badge that links to a build page, for example)
shows the same text without a link of its own. The outer link still works.

## Allow images from named sites

Open **Admin → Settings**, find the **External images** card and click **Change**.

1. Choose **Allowed from these sites**.
2. Under **Sites**, list the sites to allow, one per line, each with its scheme:

    ```text
    https://images.example.com
    https://*.cdn.example.org
    ```

3. Click **Save**.

Images from the listed sites then load inline on every page. Images from any other site are still
replaced by a link. Specivo adds exactly the listed sites to the page's Content-Security-Policy
(`img-src`), so the browser itself refuses images from any other site.

Rules for the list:

- Write the scheme and the host only, such as `https://images.example.com`. A port is allowed
  (`https://images.example.com:8443`); a path is not.
- `https://*.example.com` allows every subdomain of `example.com`, but not `example.com` itself.
  Add both lines if you need both.
- `*` alone, a wildcard over a whole top-level domain (`https://*.com`) and a wildcard in the
  middle of a name are refused.
- Plain `http://` sites are accepted, with a warning. Readers on an `https` page get a
  mixed-content warning, and the image can be changed on its way to them.
- The list can hold at most 50 sites.

Choosing **Blocked** again keeps the list, so you can switch back later without typing it again.

### Redirects

The browser also checks every redirect against the list. Many image links redirect to another
host, and the image only shows if that final host is allowed too. Attachment links on GitHub, for
example, are on `github.com` but redirect to a separate storage host, so allowing
`https://github.com` alone does not show them. To find the final host, open the image in a new tab
and look at the address bar, then allow that exact host.

!!! warning "Wildcards over shared hosting"
    Do not allow a wildcard over a domain where anyone can create a subdomain, such as a cloud
    storage domain (`*.s3.amazonaws.com`, `*.blob.core.windows.net`) or a hosted-pages domain
    (`*.github.io`). Anyone could then serve a tracking image from it. The form warns about every
    wildcard; prefer exact hosts.

## Audit and timing

Every change of the mode or the list is recorded in the [audit log](audit-log.md) as
`external_images_policy_changed`, with the old and the new values.

The worker that saves a change applies it at once. If you run more than one API worker, the others
follow within 30 seconds. A page that is already open keeps the policy it was loaded with until it is
reloaded, so content added to it afterwards can show a newly allowed image as broken.

## Email and agents

Notification emails show comments as plain text, so they never load an image from another site,
whatever this setting says. Agents that read issues and pages through the API or MCP get the
Markdown source, unchanged.

## API

Administrators can read and change the setting with
`GET` and `PUT /api/v1/admin/settings/external-images/`:

```json
{"mode": "allowlist", "sites": ["https://images.example.com"]}
```

`mode` is `blocked` or `allowlist`. A site that the rules above refuse, or `allowlist` with no
site, gets a `422` answer. Allowing images from more sites (turning the allowlist on, or adding a
site, also to the list kept while images are blocked) needs a signed-in browser session; with an API key or a login token it is refused with `403`
(`api_key_not_allowed`). Blocking images, or removing sites, works with an API key, so incident
automation can always tighten the policy. The general settings endpoint (`PATCH /api/v1/admin/settings/`) does not
accept this setting.
