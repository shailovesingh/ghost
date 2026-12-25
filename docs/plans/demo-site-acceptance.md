# Acceptance: the demo website (D75)

**Status: not started.** It needs the four recordings and a preview upload.

## Before (the orchestrator)

1. `cd ui && npm ci --ignore-scripts` (once).
2. In a terminal, from the repository folder, one run for each task: `uv run --no-sync python tools/demo/record.py 1` (then 2, 3, 4). Read every question and type `y` or `n`. It uses the real model (about 35 of the 100 Groq requests a day in all), one or two Tavily searches, and for task 3 a Notion test workspace that holds nothing else.
   Read each saved file for what no rule can catch: the Notion workspace, person or parent page name; names, phone numbers and quoted text from search results; claims or prices about real companies; anything about this computer (disk sizes, monitors); links in the report. If a run was killed, the next one names the temporary folder left behind: end its `ghost ui`, check Notion's settings, delete that folder and `C:/Users/Public/ghost-demo`.
3. `cd ui && npm run build:demo`, and `uv run --no-sync pytest -m ui tests/test_demo_site.py` (it also plays the committed recordings).
4. Upload a **preview** of `ui/demo-dist/` only. Check with Vercel's dry run that the file list is `index.html`, `vercel.json` and `assets/`, that the preview asks for a login, and that the headers of `ui/demo/public/vercel.json` are on the live address.

## The owner

1. Open the preview link and play all the tasks with Approve. Every word may be public.
2. Press Reject once: it ends at once, and says that nothing was done.
3. Type your own task: the notice appears.
4. Open it on a phone.
5. Then: "all steps matched, publish the demo".

After publishing, the orchestrator adds the link to the README.
