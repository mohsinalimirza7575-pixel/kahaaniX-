# KahaaniX

KahaaniX is a small, self-hosted video-sharing MVP with an Urdu, YouTube-inspired interface.

## Run locally

Requires Python 3.10 or later; there are no third-party packages.

```sh
python3 server.py
```

Open [http://localhost:8000](http://localhost:8000). Create an account, upload an MP4, WebM, or MOV file (up to 100 MB), then browse and watch it. Set `PORT`, `KAHAANIX_DATABASE`, or `KAHAANIX_UPLOAD_DIR` to change the server port, SQLite database, or upload directory.

## Included

- Account signup, sign-in, and sign-out
- Video and Shorts uploads, browsing, and title/description/channel search
- Subscriptions and subscription feed
- Video playback with byte-range requests, views, likes, and comments
- Channel pages and responsive Urdu interface

## Scope and deployment

This is an MVP, not a feature-complete YouTube replacement. Live broadcasting, transcoding/adaptive streaming, recommendations, moderation, notifications, and monetization need additional services and product work. Uploaded files are capped at 100 MB and stored on the server's local disk. Before public deployment, use HTTPS, configure backups and persistent/object storage, add upload and login rate limits, moderation/reporting, and a production-grade streaming/CDN provider.
