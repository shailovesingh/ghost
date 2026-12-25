# Phase 9d acceptance: tools for many files

For the owner, in `ghost ui`, on made-up files. About 10 minutes and 25 Groq requests. Status: **verified by the owner on 2026-12-25 (steps 1, 2, 5 and 6 are in Ghost's audit log, rows 57-65; steps 3 and 4 left no row there and were seen only in the orchestrator's real-model check)**.

The folder `C:\Users\Public\ghost-9d` must be one of Ghost's folders (Settings, or `ghost folders add`). It holds `alpha.txt`, `beta.txt`, `gamma.txt`, `Delta.TXT`, `north.csv` and `south.csv`.

| # | Type this | What must happen |
|---|---|---|
| 1 | Which three files in C:\Users\Public\ghost-9d are the biggest? | No question. `Delta.TXT`, `alpha.txt`, `gamma.txt`, in this order |
| 2 | Join the CSV files in C:\Users\Public\ghost-9d into all.csv | One question naming both files. After the yes, `all.csv` has the header `city,sales` once; the two source files are unchanged |
| 3 | Rename all .txt files in C:\Users\Public\ghost-9d to start with their date | One question listing four renames. **Reject it.** Nothing changes |
| 4 | The same as 3, in a new chat | While the question is open, make a new `.txt` file in the folder yourself, then approve. Ghost refuses and nothing is renamed. If the model asks again, look at the new list and reject it |
| 5 | The same as 3, in a new chat | Approve. All `.txt` files start with their date, including the one you made in step 4 |
| 6 | Sort the files in C:\Users\Public\ghost-9d into a folder for each month | One question: the new folders first, then every move. Approve: every file is in the folder of the month it was last changed |

Good to know: the date is the day the file was last changed, not when a photo was taken. Undo of a whole list comes with Phase 9e.
