# User guide

## Signing in

An administrator sends you a link. Open it within 72 hours and choose a password of 15 to 256 characters; a few unrelated words are a good choice. The link works once. Then sign in with your username, which does not depend on capitals, and that password.

You stay signed in on this browser until you choose **Sign out** or an administrator disables your account.

If you forget your password, ask an administrator for a new link. Nobody else can see your password.

After 10 wrong passwords in 15 minutes your username is locked for a while. The page says how long; a new link from an administrator lets you in at once.

## Your account

Your username at the top of the page opens your account.

- **Change password** asks for your current password. You stay signed in on this browser and are signed out on every other one. A password link you have not used stops working.
- **Sign out everywhere** ends your sessions on every browser, this one included. Use it if you lose a device. If you think someone knows your password, change it instead.

Both affect only your own account.

## Roles

There are two roles, user and administrator.

| | User | Administrator |
| --- | --- | --- |
| Search, and view the filings list | Yes | Yes |
| Ingest filings, with [your EDGAR identity](#your-edgar-identity) set | Yes | Yes |
| See and cancel an ingest | Your own | Everyone's |
| Delete filings | No | Yes |
| Unload the embedding model | No | Yes |
| Manage accounts under **Users** | No | Yes |
| Manage tokens for programs under **Tokens** | No | Yes |

Everyone shares one collection of filings, so a deleted filing is gone for all users. Users do not see the delete buttons.

Under **Users**, administrators invite people, change roles, send password links, disable or delete accounts, and see who has set an EDGAR identity. The last administrator cannot be demoted, disabled or deleted.

## Your EDGAR identity

The SEC's filing system, EDGAR, wants the name and email address of whoever requests filings. Enter yours once, under **EDGAR identity** on your account page. Without them you can search, but not ingest filings; the **Ingest** page then links to the form.

- Write your name without accents or other special letters, for example *Zoe Mueller* for *Zoë Müller*. A request to EDGAR can carry only plain ones.
- They are sent to the SEC when you ingest filings, with every request, and to nobody else. Administrators see only whether they are set.
- They are stored encrypted on the server. Your browser does not keep them.
- You can change or delete them at any time. An ingest that has already started goes on with the ones it started with.
- They are erased when an administrator deletes your account, but not when it is only disabled.

If the page says that your identity cannot be used, enter it again.

## Searching

### Weak matches

### Periods, amendments and sorting

## Ingesting filings

You see the progress of your own ingests only, and only you and administrators can cancel them. You can leave the **Ingest** page and come back: it shows your running ingest again. Administrators see their own there, too; other people's they can reach only through the API.

## The filings list
