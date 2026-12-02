# Separate review request

For a separate review, as in [leading.md](../references/leading.md#review-and-integrate). Copy the request below into a new draft, fill in each `<...>`, and send that one draft to both reviewers: `factory.py say reviewer reviewer-2 --needs-reply --file <draft>`.

Checklist for the operator:

- [ ] One full commit and its branch, the same for both reviewers.
- [ ] The tracker says only that a separate review of that commit is under way, with no findings.
- [ ] Until both verdicts are in, no finding reaches the other reviewer, the developer or the tracker owner.
- [ ] A verdict that went to someone else, a reviewer that stopped or was replaced, or a safety warning you had to pass on: recorded as the end of full separation, with the reason.
- [ ] Both verdicts sent together, then the review recorded as usual.

---

This is a separate review. Both recipients of this message review the same commit separately, and I compare the verdicts.

- **Commit:** `<full commit>` on branch `<branch>`, against `<base commit>`. Review exactly this commit, even if the branch moves.
- **Task and criteria:** <goal, acceptance criteria, ticket>
- **Verdict:** send it only to me, with `--reply-to` and this message's number. This replaces the usual copies to the developer and the tracker owner. Until I share both verdicts, don't discuss this review with the other reviewer, the developer or the tracker owner, and don't put findings on the ticket or in a shared file.
- **Safety:** a problem that could lose data, open a security hole or harm the owner's machine goes to me at once, in its own message, before you finish.
- If you can't finish, tell me why and stop.

This avoids sharing findings by mistake. It keeps nothing secret: agents on this machine can still read files, tickets, logs and each other's panes. Don't look for the other review.
