<p align="center">
  <img src="https://raw.githubusercontent.com/yogeshkrishna/Gformbot_PublicRelease/master/readme/field-guide.webp" alt="GFormBot illustrated cover with a terminal and branching form cards" width="900">
</p>

<h1 align="center">Generate synthetic responses for your Google Form.</h1>

<p align="center">
  Give GFormBot a form link, a response count, and a short description of the answers you want. It generates fictional responses with AI and submits the batch to your form.
</p>

<p align="center">
  <strong><a href="#install-and-run">Install and run →</a></strong>
  &nbsp; · &nbsp; <a href="#quick-submit">Quick submit</a>
  &nbsp; · &nbsp; <a href="#supported-forms">Supported forms</a>
</p>

## Install and run

You’ll need **Python 3.10 or newer**, an internet connection, and a public Google Form you own or have permission to use.

### Windows

Install Python, then open a new PowerShell window. [Python for Windows](https://www.python.org/downloads/windows/)

```powershell
py -m pip install --upgrade gformbot
py -m gformbot
```

### macOS

Set up pipx with Homebrew. [Install Homebrew](https://brew.sh/)

```sh
brew install pipx
pipx ensurepath
```

Open a new Terminal window and run:

```sh
pipx install gformbot
gformbot
```

### Linux

Install pipx with your distro’s package manager.

| Distro | Command |
| --- | --- |
| Ubuntu 24.04+ or Debian 12+ | `sudo apt update && sudo apt install pipx` |
| Fedora | `sudo dnf install pipx` |
| Arch Linux | `sudo pacman -S python-pipx` |

Run `pipx ensurepath`, open a new terminal, and run:

```sh
pipx install gformbot
gformbot
```

Clipboard detection uses `wl-clipboard` on Wayland or `xclip` on X11. You can always paste the link yourself.

Run `gformbot` to open the guided menu. Choose **Start a new form** to paste your link and review answers before submitting. Run `gformbot --help` for a quick overview.

When you open the menu, GFormBot checks PyPI in the background and shows an upgrade command if a newer release is available.

## Quick submit

Want to submit a bunch of responses quickly?

1. Select **Quick submit** with the arrow keys and Enter.
2. Paste the link a respondent would open or confirm the green link detected on your clipboard. Both `forms.gle` and full responder links work.
3. Enter the response count and any instructions. For answers that depend on media, add observations using the numbers in the question table, for example `Q12: The arrow points left; Q13: The card reads ABC-123`. You can also pick a guide CSV.
4. GFormBot generates and checks the full batch, then submits automatically. If it needs more answers or manual review, it saves your work under **Continue batches**.

<p align="center">
  <img src="https://raw.githubusercontent.com/yogeshkrishna/Gformbot_PublicRelease/master/readme/terminal.svg" alt="Quick submit example with a form link, five fictional event registrations, and no guide CSV." width="900">
</p>

**Prefer one command?** Replace `YOUR_RESPONDER_URL` with your form link. On Windows, you can use `py -m gformbot` in place of `gformbot`.

```sh
gformbot generate "YOUR_RESPONDER_URL" -n 5 -m "Vary the fictional signups."
```

<p align="center">
  <img src="https://raw.githubusercontent.com/yogeshkrishna/Gformbot_PublicRelease/master/readme/workflow.svg" alt="Read the form, choose answers, validate the batch, and submit over HTTPS." width="900">
</p>

Choose **Start a new form** to see the form introduction and questions before choosing where the answers come from. In **Review or edit responses**, move between responses and choose **Save and finish** to save your edits together.

## Choose your answer source

| In the wizard | Reach for it when… | What happens |
| --- | --- | --- |
| **Generate answers with AI** | You want a spread of fictional profiles, including written answers. | Uses the form’s questions and rules, your instructions, and an optional guide CSV. Larger forms are handled in groups, with related answers carried forward. |
| **Use my own answers** | You have a CSV or want to make one with your own AI tool. | Optionally copy a prompt tailored to the form, then choose a CSV. Read rows in order, shuffle them, or sample with repeats. |
| **Pick answers randomly** | You want a mix of answers for choice-heavy forms. | Samples eligible choices. Use equal chances, patterns from a guide CSV, or weights you set. AI can fill remaining written and date fields if needed. |

`--data` uses your supplied answers. `--like` uses a CSV as a guide for generating **new** answers. In the wizard, confirm a copied CSV path in green, paste it yourself, or browse with your system’s file picker. Scripted CSV imports read complete rows in order, so values from different people stay together. Choose **Start a new form** if you want to review the prepared batch before sending it.

<details>
<summary><strong>CSV and JSON formats</strong></summary>

- Use question titles, `Q1` / `Q2` numbers, or Google’s `entry.ID` field names as headers. Keep each header unique and use the exact labels for choice values.
- For grids, identify the individual rows by their entry IDs or by exported headers such as `Availability [Monday]`.
- When a checkbox choice contains a comma, use a JSON array inside the CSV cell. For example, `"[""Tea, iced"",""Water""]"` selects two choices.
- For an explicit **Other** answer, use a JSON object such as `{"choices":[],"other":"Something else"}` for a single-choice question. Checkbox questions can also include selected labels in `choices`.
- Use `YYYY-MM-DD` for dates or `MM-DD` when the form excludes the year. Append ` HH:MM` when it asks for a time. For standalone time or duration, use `HH:MM` or `HH:MM:SS`, respectively.
- For ambiguous dates exported by Google, select the date order in the wizard or pass `--date-order mdy` or `--date-order dmy`.
- A saved JSON plan belongs to the form it was prepared for. If the form changes, create a new plan. Export a CSV when you want a spreadsheet-friendly copy.

</details>

### Use your own AI API

Built-in generation uses ChatGPT’s guest service by default. To use your own key, choose **More options → Check setup → Connect an AI provider**. Pick a provider, enter the key at the hidden prompt, then press Enter to select the recommended model or choose another. Select a reasoning level or use the model’s default. **Enter advanced settings** accepts a token budget or JSON options where supported.

Choose OpenAI, Claude, Gemini, Groq, OpenRouter, xAI, DeepSeek, Mistral, Azure OpenAI, or Amazon Bedrock. When a catalog is unavailable, enter a model or deployment ID. For another service, select **Custom Chat Completions** or **Custom Responses**, enter its full OpenAI-compatible HTTPS endpoint, and confirm the destination before entering a key. Azure and Bedrock also ask for a resource endpoint.

GFormBot keeps one key in memory for the current session. Entering a new key replaces it, and **Use built-in generation** clears it.

Drafts keep their model, settings, and endpoint, so resuming an API draft requires a key for that original provider and endpoint. The usual batch limits, validation, and repair steps apply. Each API request can count toward your provider’s usage or billing.

## Supported forms

GFormBot works with **public Google Forms that accept anonymous responses**. It follows section routing for each answer set, including skipped sections and early submission. It checks the questions on that route and stops if the route is unclear or loops.

| Area | Supported |
| --- | --- |
| Written answers | Short text, paragraphs, typed email, numbers, character limits, and supported validation rules |
| Choice answers | Multiple choice, dropdowns, checkboxes, explicit Other, linear scales, and icon ratings |
| Structured answers | Multiple-choice and checkbox grids, dates, clock times, and durations |
| Form structure | Sections, routing, instructions, and confirmation messages |

The form must be open to responses without Google sign-in. Account-verified email, one-response-per-account settings, and file uploads are unsupported. Unknown controls or rules can prevent a route from running. Images and videos appear during inspection for you to review. If they matter to an AI answer, add observations in **Extra instructions** using the question numbers, such as `Q12: The arrow points left`.


Media links appear as they’re found. Click **Open image** or **Open video** once in a terminal with mouse support. Choose **Show media links** for the full list, where you can click a link, open it with Enter, or show the URLs to copy. Continuing to generation or leaving the form cancels discovery.


## Parallel submission

GFormBot starts in **Parallel** mode when you have no saved preference. It is experimental and responses can arrive out of order. To submit in order, choose **More options → Check setup → Submission mode → One at a time (safest, submits in order)**. GFormBot remembers your choice.

Scripted runs use the same preference. Pass `--parallel` or `--serial` to override it for one run.

```sh
gformbot generate "YOUR_RESPONDER_URL" --data answers.csv -n 200 --serial
```

Connections can warm during review or near the end of Quick Submit validation. GFormBot checks the current form before sending.

GFormBot saves confirmed receipts as they arrive. If an outcome is uncertain, it finishes checking the requests already in flight and keeps the remaining responses for **Continue batches**. Check the form’s responses before retrying an uncertain submission.

## Resume a batch or find its results

| What you see | What to do |
| --- | --- |
| **Ready to submit** | Open the plan from **Continue batches** to review, export, or send it. |
| **Submission interrupted** | Open **Continue batches** and choose the batch by its progress and date. Confirmed responses are skipped. |
| **A response needs checking** | Look in Google Forms or the linked sheet before choosing whether to retry. A lost connection can leave the result uncertain. |
| **AI generation or quality review interrupted** | Open **Continue batches** to reuse saved work. If the wizard offers **Continue this batch**, you can also resume right there. |
| **Looking for recent results?** | Open **More options → View recent activity** from the folder you ran the batch in. |
| **Looking for saved form instructions or links?** | Run `gformbot log --followups`. |

GFormBot tracks submission outcomes in a local journal. Keep the original plan and journal when resuming. After a completed submission, GFormBot only removes temporary files it recorded creating on this installation. Input files, plans made with `prepare`, and unverified companion CSVs stay on disk.

When you use a saved JSON plan, activity goes to `gformbot-runs.csv` in the current folder or to the log you configured locally for that form.

Choose **Clear saved batches** under **Continue batches** to permanently delete the listed batch files, including prepared plans and listed copies. This also deletes eligible temporary batches and verified AI drafts in GFormBot’s drafts folder. GFormBot reports files it keeps because they are unreadable, changed, or in use. Unlisted backups, imported CSVs, and submission recovery records stay on disk.

For a built-in AI draft that needs a media observation, save it in a JSON file such as `{"evidence":{"Q12":"The arrow points left"}}` and run `gformbot prepare --resume DRAFT.json --quality POLICY.json` with your actual file paths. You can review and submit the resulting plan from **Continue batches**. To resume a draft made with your own API, reconnect the original provider and endpoint in **Check setup**, then open it from **Continue batches** in the same session.

## Command guide

Run these after `gformbot` or `py -m gformbot` on Windows. Add `--help` after a command to see its full usage.

| Command | What it does |
| --- | --- |
| `prepare "URL" -n 5 -m "Use fictional attendees"` | Generate and save five answers for review. |
| `prepare "URL" --data answers.csv -n 2` | Save two validated CSV rows without sending. |
| `prepare --resume "DRAFT.json"` | Continue a saved AI draft using its original form link. |
| `preview [PLAN.json]` | Open a saved plan in the default app. Omit the path to choose from unfinished plans. |
| `generate "URL" --data "PLAN.json"` | Submit the plan’s remaining responses. |
| `generate "URL" --like guide.csv -n 3` | Generate and submit three responses guided by a CSV. |
| `doctor --check` | Check the local setup and output folder. |
| `log --last 10` | Show recent outcomes. Use `--details` for diagnostics and any saved answers, or `--followups` for directions and links. |
| `log --clear [LOG_PATH]` | Clear activity for the default log or a specific log, including its follow-ups. |
| `config` / `config --edit` / `config --reset` | View, edit, or reset the saved form settings in this folder. |
| `reset` | Clear known activity, managed batches and drafts, and preferences. Remove the saved form settings in this folder. |
| `--version` | Show the installed version. |

`-n` accepts 1–500. Without it, the command uses a matching saved count or defaults to one. A saved plan already has an exact count. For AI generation, `--quality POLICY.json` lets you set exact answers, allowed values, or rules for linked fields. For example, `{"fields":{"Q2":{"email_domain":"example.com","name_from":1}}}` derives the email in Q2 from the name in Q1 and uses a reserved test domain.

Cleanup commands ask for confirmation. Use `--yes` in scripts. To clear older CSV logs from other folders, pass each path to `gformbot log --clear`. Confirmed and uncertain submission records are kept so that existing plan copies can still resume safely.

## Troubleshooting

- **The terminal can’t find `gformbot`.** On Windows, run `py -m gformbot`. If you installed with pipx, run `pipx ensurepath` and open a new terminal.
- **The file picker doesn’t open.** Paste the CSV path into the wizard. Browsing requires a desktop session with a system file picker. On Linux, this uses the desktop portal.
- **Google asks you to sign in.** Check the form’s publishing and access settings. The form must accept anonymous responses.
- **A CSV answer was rejected.** Check the row and field in the error, then match the form’s option labels or date format exactly.
- **AI generation paused.** The guest service can limit access. If you chose your own API, check model access, the key, and your provider quota. Reopen the saved draft or use a CSV.
- **Need to go back in the wizard?** Press Backspace twice. In a text field, clear it first.

## Data and privacy

Inspection and submission talk directly to Google over HTTPS. The visual response editor runs locally in your default browser. AI mode sends form text, instructions, and relevant guide or answer data to the active provider. Providers apply their own retention policies. CSV and saved-plan workflows can run without AI.

Activity logs save summaries by default. Add `--log-answers` to `gformbot generate` to save full answers for a debugging run. Local plans, drafts, and older or opted-in logs may contain full answers. Keep those files private and label synthetic responses when sharing results or combining them with real submissions.

GFormBot automatically reports a random installation ID and a cumulative count of confirmed responses to its Cloudflare receiver. Reports omit form links, answers, files, and API keys. Reinstalling with the same local state keeps the same ID. Clearing that state creates a new ID on the next launch.

To contact the maintainer, choose **More options → Send feedback**. Choosing **Send feedback** checks the cooldown using GFormBot’s random installation ID before asking you to type. If you confirm sending, GFormBot sends your text, that installation ID, and a random reference to prevent duplicate delivery.

### Uninstall

To clear known activity, temporary batches, and preferences, run `gformbot reset` first. Exports and submission recovery records stay on disk. Remove the app with `pipx uninstall gformbot`, `py -m pip uninstall gformbot` on Windows, or `python3 -m pip uninstall gformbot` for a pip install on macOS or Linux.

If you used **Remember key** on Windows in an older release, remove the GFormBot entry under **Credential Manager → Windows Credentials → Generic Credentials**.

## Project links

<details>
<summary><strong>Run from source or contribute</strong></summary>

Clone or download the repository, then open a terminal in the folder containing `pyproject.toml`. To try the checkout, run `python -m pip install .`. For development, install `".[dev]"` instead and run `python -m pytest -q`. The contribution guide explains the project’s checks and review process.

</details>

[PyPI](https://pypi.org/project/gformbot/) · [Changelog](https://github.com/yogeshkrishna/Gformbot_PublicRelease/blob/master/CHANGELOG.md) · [Contributing](https://github.com/yogeshkrishna/Gformbot_PublicRelease/blob/master/CONTRIBUTING.md) · [Issues](https://github.com/yogeshkrishna/Gformbot_PublicRelease/issues) · [Security](https://github.com/yogeshkrishna/Gformbot_PublicRelease/blob/master/SECURITY.md)

[Apache 2.0 license](https://github.com/yogeshkrishna/Gformbot_PublicRelease/blob/master/LICENSE) and [MIT notice for the ChatGPT protocol adaptation](https://github.com/yogeshkrishna/Gformbot_PublicRelease/blob/master/LICENSE-chatgpt-protocol).
