---
description: External images in Specivo — why images stored on other sites are blocked by default, how readers see them, and how an administrator allows images from named sites or has Specivo copy them.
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

## Copy images into Specivo

Choose **Copied into Specivo** to show images from other sites without readers ever contacting
those sites. Specivo downloads each image once, on its own server, and pages show that copy.
Images from the sites under **Sites** still load straight from there; leave the list empty to copy
everything.

How it works:

- The first time a page with a new image is shown, the reader sees the same link as in the
  blocked mode, reading *not copied*. Once a minute Specivo hands a small batch of waiting
  images to the background worker (`EXTERNAL_IMAGE_COPY_BATCH`, default 10), which downloads
  them; once it has the copy, the image shows the next time the page is loaded. The batch keeps
  copies from crowding out mail and notifications on the same worker. The web server itself never
  downloads anything.
- One copy serves every page that shows the same image address.
- Only PNG, JPEG, GIF and WebP images are copied. Specivo checks the file itself, not what the
  other site says it is. SVG images are never copied, because they can hold scripts.
- The worker connects only to public internet addresses. An address on your own network (private,
  loopback, link-local or cloud metadata addresses) is refused, also when a redirect leads there
  or the host name resolves there. Only the web ports (80, 443, 8080 and 8443) are used. It follows
  at most five redirects, sends no cookies, accepts no compressed answers and gives up after 30
  seconds.
- Each image is held to the attachment size limit (`ATTACHMENT_MAX_SIZE_MB`). All copies together
  are held to `EXTERNAL_IMAGE_COPY_QUOTA_MB` (default 1024). Once the quota is full, new images stay
  links and are tried again a day later.
- A site that answers *too many requests* (429) or fails for a moment is tried again later, up to
  four times, waiting longer each time (1, 4 and 16 minutes, or as long as the site asks, up to an
  hour). After the fourth failure the image stays a link: a site that is down for longer than about
  20 minutes when an image is first copied is not tried again; only a changed image address is
  copied anew.
- Copies are served only to signed-in readers, and to visitors without an account where
  anonymous access (**Admin → Settings → Anonymous access**) is on. A copy can only be fetched with
  the address of the page's image, which only someone who read that page knows. That address does
  not expire: a reader who saw it keeps it after losing access to the project, and anyone who can
  write Markdown can tell whether a page somewhere already shows a given image (its copy then
  appears at once).
- New image addresses are taken more slowly than the batch drains them: at most 5 a minute per
  reader (per address for visitors without an account), and at most one batch a minute in all.
  No new address is taken while 50 of the reader's own, 100 from the same site, or 500 in all
  wait for their download; addresses waiting for a later retry do not count. An image not taken
  stays a link and is asked for again the next time its page is loaded.
- A copy that no page has shown for 30 days, and whose site no issue, comment, wiki page,
  decision, version, meeting or recurring task text (including earlier versions) names any more,
  is deleted by a nightly task. The check is by site, not by full address, so a copy is never
  deleted while a page may still show it. Copies are stored under `external-images/` in the attachments directory.

The **External images** settings page shows how much of the quota is used and lists the latest
images that could not be copied (site and path, without the query, which may carry a token), with
the reason. Each image that ends up not shown is also
recorded in the [audit log](audit-log.md) as `external_image_copy_failed`, with its host (not its
full address, which may carry a token) and the reason.

Turning copying on lets anyone who can write Markdown make your server download from an address
they choose. The checks above keep those downloads to public images, but if your server must not
contact the internet at all, keep images blocked.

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

`mode` is `blocked`, `allowlist` or `copy`. A site that the rules above refuse, or `allowlist`
with no site, gets a `422` answer. Allowing images from more sites (turning the allowlist or
copying on, or adding a site, also to the list kept while images are blocked) needs a signed-in browser session; with an API key or a login token it is refused with `403`
(`api_key_not_allowed`). Blocking images, or removing sites, works with an API key, so incident
automation can always tighten the policy. The general settings endpoint (`PATCH /api/v1/admin/settings/`) does not
accept this setting.
