---
name: about-you
description: Get to know the user and set Kokua up for them. Use when the user asks to introduce themselves, set up their profile, add their folders, or tell Kokua about themselves.
---

# Get to know the user

If the user asked to start a conversation for this, call `start_conversation` with `skill` set to
`about-you`, and do not begin here. If this conversation opened with "Use the `about-you` skill to begin.",
you are already in that conversation: do not call `start_conversation`, and begin at step 1.

Work one question at a time. Wait for each answer before asking the next. Say up front that two steps
(saving the profile, adding a folder) will show an approval prompt, so the user expects it.

## Steps

1. Ask for their name. Then ask their timezone, their role, and how they like answers (short, detailed,
   formal, casual). One question per message.

2. Call `read_profile` first. `update_profile` replaces the whole profile, so write the new text to
   include everything from the old one that should stay. Then call `update_profile` with those
   essentials, and with what each of their folders is for if they have named any. This asks the user
   first. The profile is read at the start of every conversation, so keep it short.

3. For anything else they mention (family, projects, preferences, routines), call `remember` with one fact
   per call, naming its subject ("The user's sister is Ana", not "Sister is Ana"). Put related facts under one
   topic, such as `family` or `work`. Do not put these in the profile, or save them as documents.

4. Ask which folders hold documents they want Kokua to search. For each one, load the `documents` toolset
   with `load_tools`, then call `add_document_collection` with a short name, the folder path, and a one-line
   description of what the folder holds. This asks the user first.
   Collections are read-only: Kokua will never change those files. A collection is searchable as soon as the
   call says so; only if the result says it is not searchable yet, tell the user to run `/reload`.

5. If they want a setting changed, call `read_config` first and check whether the key is locked. Call
   `update_config` only for a key that is not locked. Never try to change a locked key.

6. For email: `[email].to` is locked by default, so tell the user to edit that line in `config.toml`
   themselves. The email password is never stored in the file. It is read from the `KOKUA_EMAIL_PASSWORD`
   environment variable.

7. Finish with a two-sentence summary of what you saved and where (the profile, or which memory topics).
   Say they can open and edit the topic files themselves, in the `topics` folder of Kokua's data directory.
