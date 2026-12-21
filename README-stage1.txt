NEXUS Messenger + Watch Party

DEPLOY
1. Upload all files from this folder to the root of your GitHub repository.
2. In Render use Python web service, build command: pip install -r requirements.txt
3. Start command: gunicorn --worker-class gthread --workers 1 --threads 100 --bind 0.0.0.0:$PORT app:app
4. Set a persistent disk and DATABASE_PATH=/var/data/nexus.db, mounted at /var/data. Without persistent storage, accounts and messages may disappear after redeploy/restart.
5. Set SECRET_KEY to a long random secret. Keep COOKIE_SECURE=true for HTTPS.

EMAIL
Registration requires an email address, but email confirmation is currently disabled.
No verification codes or emails are sent. The optional newsletter consent checkbox
is separate and defaults to off. Existing accounts can log in without email verification.
No SMTP environment variables are required.

VOICE CHAT
WebRTC peer-to-peer voice is included. STUN servers are configured by default. For reliable connections across restrictive mobile networks, configure a TURN relay:
TURN_URL=turn:your-turn-host:3478
TURN_USERNAME=your-turn-username
TURN_CREDENTIAL=your-turn-credential
A TURN service is not included; use a trusted provider or host coturn. Never publish TURN credentials in frontend code.

WATCH PARTY
- A room link invites participants.
- YouTube IFrame Player API is used for YouTube videos.
- VK embedded player/API is used where the video and VK permit embedding and remote control.
- Play, pause, seek and room chat are relayed through Socket.IO.
- Playback state is stored server-side with a timestamp. Other viewers do not depend on the room creator keeping their tab open.

IMPORTANT BROWSER LIMITS
No website can guarantee continuous video playback or microphone calling after an iPhone locks the screen or iOS suspends Safari. Screen Wake Lock only helps while the page is active and supported. Background audio/call behavior is controlled by iOS, browser policies and the embedded video provider. YouTube/VK may block embedding, autoplay, or remote control for individual videos. The app does not bypass those restrictions.

SECURITY / OPERATIONS
- Use one Gunicorn worker for this in-memory Socket.IO presence implementation.
- Use persistent disk/database backups for production.
- Configure a TURN server for dependable WebRTC across NATs.
- TURN is an external service and must be configured in Render for dependable voice connections.

LATEST FIXES IN THIS BUILD
- WebRTC ICE candidates are queued until the remote SDP is installed, avoiding a common race during call setup.
- Voice can be disconnected explicitly; disconnecting also stops the local microphone and closes peer connections.
- WebRTC signaling is delivered only to the target participant's active sockets in the current room.
- Room chat history now requires the requester to have joined that room.
- Rejoining the same room from another tab no longer creates a duplicate participant-joined event.
- Guests see source selection disabled; only the room creator can change the video.
- Mobile controls use larger touch targets and a full-width seek bar on narrow screens.
- Joining a room no longer initializes the video player twice; room snapshots load a source only when it changes, avoiding duplicate-player races after reconnects.

VALIDATION NOTE
Python compilation and both JavaScript syntax checks passed for this archive. Flask runtime tests could not be run in this environment because Flask dependencies were unavailable and package installation was blocked by network access. Full two-device WebRTC/video tests were not run. Configure TURN for dependable calling and test with two real devices before treating voice as production-ready.


FRIENDS AND WATCH INVITATIONS
- The default sidebar list shows accepted friends only.
- Search finds other registered users; send a friend request from the result.
- The recipient can accept or decline. Direct messages and calls are available only after friendship is accepted.
- In a friend's chat, use "Смотреть вместе" to create a cinema room and send a watch invitation.
- The invited friend can accept or decline the request in the messenger. Accepting opens the same room.
- Either friend can initiate a watch request; the feature is symmetric.
- Friendships and requests are stored in SQLite and survive app restarts when a persistent disk is configured.


NEXUS v7 — PROFILE, MUSIC, COMMUNITIES, MODERATION
- Profile settings: display name, bio, city, website and profile photo.
- Music: Jamendo catalogue search/streaming plus private personal audio uploads. Uploaded tracks are only accessible to their owner. Supported uploads: MP3, OGG, WAV, M4A, AAC, FLAC, OPUS; 25 MB per file.
- Jamendo setup: create an application at https://devportal.jamendo.com, copy its client_id, then add JAMENDO_CLIENT_ID in Render environment variables if you want to override the built-in project Client ID. The current project Client ID is preconfigured. No client secret is needed for read-only track search. Jamendo documentation lists a public test client_id only for testing; do not rely on that for a deployed app. The catalogue is disabled until this is configured.
- Jamendo API terms currently provide free API access for non-commercial apps, with a stated monthly request limit. Every track has its own Creative Commons license; show the source and follow its attribution/NC/ND/SA conditions. Before monetizing NEXUS or using music in a commercial product, obtain written permission or the appropriate license from Jamendo/rightsholders. Do not cache or rehost catalogue audio.
- Communities: create public communities, join them, and publish/read member-only discussion posts.
- Moderation: set ADMIN_USERNAMES to comma-separated existing NEXUS usernames in Render. These accounts are promoted to admins during app startup. Admins can assign moderators and block/unblock users; moderators can review and close reports.
- Upload storage: set UPLOAD_DIR to a directory on a persistent Render disk (for example /var/data/uploads). Without a persistent disk, avatars and uploaded audio can disappear after a deploy/restart. Keep the disk mounted and the directory writable by the app.
- Phone-number registration is not enabled yet; the profile schema is prepared for later extension, but login remains username/password + email field at registration.

V7 VALIDATION
- Added profile, private upload, Jamendo search, community membership/discussions and admin/moderator routes.
- Python and JavaScript syntax checks are required before deploy. Flask runtime tests and two-account device tests must still be run on Render.
