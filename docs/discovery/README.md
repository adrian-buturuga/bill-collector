# Provider discovery

Before writing a connector, we need to know how a provider describes its bills: which field
holds the amount left to pay, what the status words are, and so on. These throwaway
scripts find that out with your own account, without writing down any of your data.

Once the connectors are built, the owner of the accounts tries them for real:
[First check with real accounts](first-check.md).

## Running a script

Use a normal terminal window (PowerShell on Windows, any shell on Linux), in the project
folder:

```sh
python -m uv run python tools/discovery/ppc.py
python -m uv run python tools/discovery/engie.py
```

Each script explains what it will do, then asks for the email and password of your account.
The password is not shown while you type. Press Ctrl+C at any time to stop; nothing is
written then.

Run each script once. If the login is refused, check your password on the provider's own site
or app before trying again, because repeated wrong logins can lock an account.

For Digi and Vodafone, run:

```sh
python -m uv run python tools/discovery/digi.py
python -m uv run python tools/discovery/vodafone.py
```

On Windows use PowerShell (Windows Terminal or the normal console), not Git Bash, which
cannot hide what you type.

### Digi

1. Enter the email and password of My Digi.
2. If Digi asks for a code, the script lists where it can be sent. Type the number of your
   choice. Only then is a code requested, once. An empty answer stops the script.
3. Type the code you received. It is tried once. If it is refused, run the script again later
   rather than straight away.

If Digi has several addresses and asks which one, the script takes the first. It reads the
list of bills, the details of your current bills and of up to three paid ones.

### Vodafone

The script never asks for your Vodafone password. It uses the two tokens that your browser
holds after you sign in.

1. In a desktop browser, sign in at [vodafone.ro](https://www.vodafone.ro) ("Intră în contul
   tău").
2. Press F12, open **Console**, paste this command and press Enter. The browser may first
   ask you to type `allow pasting`.

   ```js
   copy(JSON.stringify(JSON.parse(JSON.parse(localStorage['persist:root']).auth).baseSSO))
   ```

3. **Never give the copied text to anybody**: no person, chat, email, web page or assistant.
   Whoever has it can use your Vodafone account as you. This command and this script are the
   only places it is meant for. Do not run commands that other people send you in the
   console.
4. **Close the vodafone.ro tab without signing out.** Signing out ends the session, and a tab
   left open renews the same tokens, which spoils the copy.
5. Run the script, paste the text at the prompt (right click, or Ctrl+V) and press Enter.
   Nothing appears while you paste.
6. Then copy something else, so that the tokens do not stay in the clipboard. If Windows
   keeps a clipboard history (Win+V), delete the entry there.

The script renews the tokens once, so the copied text stops working. The new tokens stay in
the script's memory and are gone when it ends. For another run, sign in and copy again.

`vodafone.py --how-long` is optional, to learn how often the app must renew the session. It
does the same, writes the file, and then renews after 1, 2, 4 and 8 hours (15 hours in all),
stopping at the first refusal. It prints the longest pause that worked. Leave the window open
and keep the computer awake; Ctrl+C stops it and keeps the file.

#### Two services

`vodafone.py --two` checks whether two services (for example phone and TV) can be read side by
side. Vodafone answers for the service that was selected on the website when the tokens were
made, so you copy them twice.

1. Start the script in PowerShell:
   `python -m uv run python tools/discovery/vodafone.py --two`
2. In the browser, sign in as above and select service 1.
3. Copy with the console command of step 2 above, and paste into the script at
   "service 1 selected". Press Enter.
4. **Straight after that paste**, without signing out, select service 2 on the website, wait for
   its page to load, and run the same command again.
5. **Straight after the second copy**, close the vodafone.ro tab without signing out. Then paste
   at "service 2 selected" and press Enter.
6. Copy something else, so that the tokens do not stay in the clipboard. If Windows keeps a
   clipboard history (Win+V), delete **both** entries there.
7. Press Enter in the script to start.

Be quick in steps 4 and 5 because an open tab renews the same tokens, and a renewed pair no
longer works. For the same reason, a pair refused at its first renewal is not conclusive: it
says nothing about reading two services side by side. Copy both again and run once more. A
paste that cannot be read is asked for again, at most three times.

It renews each pair twice and reads bills, but never selects a service itself. It ends by saying
whether both services can be read side by side, or which pair stopped working and when, and
what could not be told. The file is `discovery-output/vodafone-two-<date>.json` and holds only
counts, yes/no answers and fixed words.

`vodafone.py --two --how-long` then renews both pairs after 1, 2, 4 and 8 hours (15 hours in
all), leaving out a pair that fails, and asks each once more which billing account it answers
for. When the waiting ends, also if you stop it with Ctrl+C, it writes a second file: share the
last one named under "Written:". If neither pair works by then, there is no waiting and no
second file.

## What a script does

- It signs in once and never repeats a failed request, a password, a code or a renewal. For
  Engie it also renews the session
  once, at the end, to see whether that works. One Engie balance is asked for in a second format
  if the first is rejected.
- It only reads: locations, contracts, balances, bills and payments. It never pays anything or
  submits a meter reading. Choosing an address at Digi is the only thing it selects.
- It makes no more than 40 requests, one per second. For PPC and Engie it looks at no more
  than 5 locations.
- It talks only to the provider, over an encrypted connection, using the request format of the
  provider's mobile app (PPC, Engie) or website (Digi, Vodafone). To Digi and Vodafone it
  names itself `DiscoveryScript/1.0`, not a browser, and says that the request belongs to their
  own site (`Origin` and `Referer`).
- It stops if the provider refuses a request, says there were too many, or answers with bot
  protection or a captcha. It does not try to get around that. What it learned until then is
  still written.
- If Digi refuses the sign-in and the script says its page has an invisible reCAPTCHA
  (`invisible_captcha_seen` in the file), the refusal may be due to that and not to your
  password. Do not run the script again.
- Some Digi pages carry the mark of a protection service even when nothing is blocked: the
  script goes on only if the page holds the form, the address choice or the bills that this
  step expects, and notes `protection_mark_seen`.
- An empty or unknown page where the bills belong is not taken as "no bills": the run ends as
  not understood, with an outline of that page.
- Some failures do not end the run: a missing address page or bill details at Digi, and at
  Vodafone one billing account that is refused (403), not found or not understood, or one of
  the two lists of accounts. They are recorded and the rest is still read. At the third
  refusal the script stops.

## What is stored

One new file, `discovery-output/<provider>-<date>.json`. Git ignores that folder. The file has:

- `requests`: which questions were asked and whether each one worked;
- `facts`: counts and yes/no answers, such as how many bills there are or whether the balance
  equals the unpaid bills. `null` means the script could not tell;
- `shapes`: the field names of each answer, with a type in place of every value. For example,
  `"str:date(dd.mm.yyyy)"` stands for a date and `"str:decimal(,)"` for an amount. `<list>` is
  the number of items, and `<missing>` means that not every item has the field.

The only values kept as they are come from a fixed list of status fields, and only if every
word is on a fixed list of status words, such as "neachitata" or "paid". Any other text there
becomes `str:unrecognised-status`. For Engie, status numbers from 0 to 99 are shown as `code:5`.

Field names are kept, because they are what we need. A field name is replaced by `<key>` or
`<id>` if it has digits (other than a version such as `V4`), or shares a word with your email or
with any value the provider sent, unless that word is a common one for fields.

Your email, password, session, names, addresses, amounts, dates and account numbers are not
stored.

Digi answers with web pages, so for it the file has no shapes of them. Instead `facts` holds
`outlines`: the tag, class and attribute names of the lists of bills, never a text or a value.
A class or attribute name is kept only if it is made of words from a fixed list, else it
becomes `<key>`. `cookies` holds how many days each cookie lasts and, of its name, only the
words from that list, joined with `_`; a name without any becomes `<key>`.

For Digi and Vodafone, a part that fails the check below is left out, the file says which in
`left_out`, and nothing is written only if the rest fails too.

Before writing, the script checks the finished text again: every word in it must be one
of the script's own, a safe field name or a status text, and your email, password and session
may not appear anywhere. If the check fails, it writes nothing and tells you so.

One risk remains: if the provider uses a one-word name, such as a surname, as a field name, and
that name appears nowhere else in its answers, it would stay in the file.

## Before you share the file

Open it in a text editor and read it through. It is short. Check that:

- the words under `status_texts`, `status_values` and `status_words`, and next to fields named like `status`
  or `paid`, are only statuses;
- no field name is a person, a street or a town (the remaining risk described above);
- there are no amounts, dates, email addresses or long numbers. Small numbers are
  counts, and `code:` numbers are statuses.

If anything looks personal, do not share the file. Say which provider it was and what kind of
data you saw, without copying it.

The file does show how many locations and bills the account has. If you would rather not share
that, change those numbers first.
