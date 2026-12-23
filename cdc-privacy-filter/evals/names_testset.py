"""Invented names on invented web pages and bank statements, with the exact place of every name.

Two sets that share no name and no layout: "tune" is for choosing settings, "held" is only for reporting.
Everything is made up. Web pages are in the text form AgentPath reads (Playwright's page description).
In a template {F} is a full name, {U} a sign-in name such as omar.farid, {C} the name in capitals,
{G} a first name alone. A number repeats the same person: {F1} ... {U1}."""
import random
import re

PEOPLE = {
    "tune": """Ayesha Siddiqui|Bilal Rasheed|John Miller|Maria Lopez|Hina Tariq|Usman Ghani|Tom Baker|Nadia Hussain|Omar Farooq Khan
Sana Mirza|Daniel Wright|Fatima Zahra Naqvi|Imran Qureshi|Laura Schmidt|Kamran Akmal Butt|Wei Zhang|Rabia Anwar|Peter Novak|Zainab Chaudhry|Hamza Yousuf""",
    "held": """Areeba Nadeem|Faisal Mehmood|Grace Turner|Carlos Mendes|Sadia Rehman|Junaid Iqbal|Emily Carter|Noman Ijaz|Muhammad Asif Javed
Mehwish Aslam|Oliver Grant|Khadija Tul Kubra|Shahid Latif|Anna Kowalski|Waqas Ahmed Sheikh|Li Chen|Bushra Kanwal|Mark Dawson|Tahira Bibi|Arslan Haider""",
}
PAGES = {"tune": [
    '''- banner:
  - link "Home":
    - /url: /
  - navigation "Main":
    - list:
      - listitem:
        - link "Projects" [cursor=pointer]
      - listitem:
        - link "Reports" [cursor=pointer]
  - button "{U1} Lite" [cursor=pointer]:
    - generic: {G1}
    - text: {U1}
- main:
  - heading "Pick up where you left off" [level=1]
  - textbox "Search chats"
  - button "New chat" [cursor=pointer]
  - generic: Claude Haiku, economy
  - list:
    - listitem:
      - button "Quarterly summary" [cursor=pointer]
    - listitem:
      - button "Shared by {F2}" [cursor=pointer]
  - button "Upgrade plan" [cursor=pointer]
- contentinfo: Terms Privacy Help''',
    '''- heading "Team members" [level=2]
- button "Invite" [cursor=pointer]
- table:
  - rowgroup:
    - row "Name Role Status Actions"
  - rowgroup:
    - row "{F1} Admin Active Edit Remove":
      - cell "{F1}"
      - cell "Admin"
      - button "Edit" [cursor=pointer]
    - row "{F2} Viewer Invited Edit Remove":
      - cell "{F2}"
      - cell "Viewer"
      - button "Remove" [cursor=pointer]
    - row "{U3} Editor Active Edit Remove":
      - cell "{U3}"
      - cell "Editor"
- button "Next page" [cursor=pointer]
- combobox "Rows per page": "25"''',
    '''- navigation:
  - link "Accounts" [cursor=pointer]
  - link "Transfers" [cursor=pointer]
  - link "Beneficiaries" [cursor=pointer]
  - button "Log out" [cursor=pointer]
- main:
  - text: Welcome back, {G1}
  - heading "Saved beneficiaries" [level=2]
  - list:
    - listitem: {C2} Current account Send money
    - listitem: {F3} Savings account Send money
    - listitem: K-Electric Utility bill Pay
  - button "Add beneficiary" [cursor=pointer]
  - dialog "Confirm transfer":
    - text: To {F2}
    - button "Confirm" [cursor=pointer]
    - button "Cancel" [cursor=pointer]'''],
 "held": [
    '''- complementary:
  - img "Company logo"
  - tree:
    - treeitem "Inbox 12" [selected]
    - treeitem "Drafts"
    - treeitem "Archive"
  - menuitem "Signed in as {U1}" [cursor=pointer]
- main:
  - toolbar:
    - button "Reply" [disabled]
    - button "Forward" [disabled]
  - listbox "Messages":
    - option "{F2} Invoice for November 09:14"
    - option "{F3} Meeting moved to Monday Yesterday"
    - option "Support team Your ticket was closed Monday"
  - article:
    - heading "Invoice for November" [level=3]
    - text: From {F2} to {G1}
    - paragraph: Please find the invoice attached.
    - button "Download attachment" [cursor=pointer]
- status: All changes saved''',
    '''- tablist:
  - tab "Pending 3" [selected]
  - tab "Approved"
  - tab "Rejected"
- grid "Payment approvals":
  - row "Ref Requested by Amount Approver"
  - row "PR-1041 {F1} 125,000.00 {F2}":
    - gridcell "PR-1041"
    - gridcell "{F1}"
    - gridcell "125,000.00"
    - gridcell "{F2}"
    - checkbox "Select row"
  - row "PR-1042 {U3} 8,450.00 {F2}":
    - gridcell "{U3}"
    - checkbox "Select row"
- button "Approve selected" [cursor=pointer]
- button "Export to Excel" [cursor=pointer]
- link "Audit trail" [cursor=pointer]:
  - /url: /audit''',
    '''- heading "Customer profile" [level=1]
- button "{F1} Premium" [cursor=pointer]
- group "Details":
  - text: Customer name
  - text: {C1}
  - text: Relationship manager
  - text: {F2}
  - text: Branch
  - text: Clifton
  - text: Product
  - text: Islamic Savings
- switch "Email alerts" [checked]
- tab "Statements" [cursor=pointer]
- tab "Cards" [cursor=pointer]
- region "Recent activity":
  - listitem: Limit changed by {U3} on 4 December
  - listitem: Address verified by {F2}
- button "Close account" [cursor=pointer]
- button "Download statement" [cursor=pointer]''']}
STATEMENTS = {"tune": [
    '''ACCOUNT STATEMENT                                   Page 1 of 1
Account Title : {C1}
Account Type  : CURRENT ACCOUNT          Currency : PKR
Date        Particulars                                  Debit        Credit       Balance
01-NOV-26   Opening Balance                                                         250,000.00
03-NOV-26   IBFT FROM {C2} MEEZAN BANK                              45,000.00      295,000.00
05-NOV-26   CASH WITHDRAWAL ATM CLIFTON                 20,000.00                  275,000.00
09-NOV-26   CHEQUE PAID {C3}                            75,500.00                  199,500.00
12-NOV-26   PROFIT CREDITED                                          1,204.55      200,704.55
18-NOV-26   UTILITY BILL PAYMENT K-ELECTRIC              9,310.00                  191,394.55
25-NOV-26   RAAST TRANSFER TO {C2}                      12,000.00                  179,394.55
30-NOV-26   WITHHOLDING TAX                                310.20                  179,084.35
Closing Balance                                                                    179,084.35''',
    '''Statement of Account
Customer: {F1}
Period: 1 Nov 2026 to 30 Nov 2026
Date | Description | Withdrawal | Deposit | Balance
02/11/2026 | Salary transfer | | 180,000.00 | 212,400.00
04/11/2026 | Online transfer to {F2} | 30,000.00 | | 182,400.00
11/11/2026 | Cash deposit by {F3} | | 15,000.00 | 197,400.00
16/11/2026 | Service charges | 250.00 | | 197,150.00
Prepared by {F4}'''],
 "held": [
    '''BANK OF THE INDUS LIMITED      SHAHRAH-E-FAISAL BRANCH
{C1}
STATEMENT FROM 01/11/26 TO 30/11/26        PKR
TXN DATE VALUE DATE DESCRIPTION                          DR            CR            BAL
01/11/26 01/11/26   B/F                                                              88,120.10 CR
02/11/26 02/11/26   INWARD CLEARING {C2}                  14,000.00                  74,120.10 CR
06/11/26 06/11/26   FUNDS TRANSFER {C3} HBL                             62,500.00   136,620.10 CR
10/11/26 10/11/26   POS PURCHASE IMTIAZ STORE              6,745.00                  129,875.10 CR
15/11/26 15/11/26   DIVIDEND INCOME                                      3,300.00   133,175.10 CR
21/11/26 21/11/26   PAY ORDER ISSUED FAVOURING {C3}       50,000.00                  83,175.10 CR
28/11/26 28/11/26   EXCISE DUTY                               96.00                  83,079.10 CR''',
    '''Monthly e-Statement
Dear {F1},
Date         Details                                   Amount (PKR)     Running balance
03 Nov 2026  Received from {F2}                        +22,000.00       64,310.00
07 Nov 2026  Mobile top-up                             -1,000.00        63,310.00
13 Nov 2026  Sent to {F3}, rent                        -40,000.00       23,310.00
19 Nov 2026  Refund online order                       +2,150.00        25,460.00
27 Nov 2026  Loan instalment {G4}                      -5,000.00        20,460.00
Queries: ask for {F4} at the counter.''']}
# Not names and not personal: masking one of these is the harm we count.
HARMLESS = """Home Projects Reports Claude Haiku Upgrade Terms Privacy Help Admin Active Viewer Invited Editor Edit Remove Accounts Transfers
Beneficiaries K-Electric Confirm Cancel Inbox Drafts Archive Reply Forward Invoice Meeting Support Pending Approved Rejected Approver Select Export
Excel Audit Premium Branch Product Savings Statements Cards Limit Address Opening Closing Balance IBFT CASH WITHDRAWAL ATM CHEQUE PAID PROFIT UTILITY
RAAST TRANSFER WITHHOLDING TAX Salary Deposit Service charges INWARD CLEARING FUNDS POS PURCHASE IMTIAZ DIVIDEND PAY ORDER EXCISE DUTY Refund Loan
instalment Mobile Amount Currency PKR Lite Log Welcome Current Search""".split()


def _forms(person, rng):
    first, last = person.split()[0], person.split()[-1]
    user = rng.choice([f"{first}.{last}", f"{first}.{last}", f"{first}_{last}", f"{first[0]}{last}"]).lower()
    return {"F": person, "U": user, "C": person.upper(), "G": first}


def build(which, copies=4, seed=7):
    """-> [{"id", "kind", "text", "names": [(start, end, form)]}]"""
    rng, out = random.Random(f"{which}{seed}"), []
    people = PEOPLE[which].replace("\n", "|").split("|")
    for kind, templates in (("page", PAGES[which]), ("statement", STATEMENTS[which])):
        for t, tpl in enumerate(templates):
            for c in range(copies):
                who = {str(i + 1): _forms(p, rng) for i, p in enumerate(rng.sample(people, 4))}
                text, names, at = "", [], 0
                for m in re.finditer(r"\{([FUCG])(\d)\}", tpl):
                    text += tpl[at:m.start()]
                    n = who[m[2]][m[1]]
                    names.append((len(text), len(text) + len(n), m[1]))
                    text, at = text + n, m.end()
                out.append({"id": f"{which}-{kind}-{t}-{c}", "kind": kind, "text": text + tpl[at:], "names": names})
    # Real pages are long: the same pages one after another, about 3,800 characters each.
    pages = [d for d in out if d["kind"] == "page"]
    for c in range(copies):
        text, names = "", []
        for d in pages[c::copies] + pages[(c + 1) % copies::copies]:
            names += [(s + len(text), e + len(text), f) for s, e, f in d["names"]]
            text += d["text"] + "\n"
        out.append({"id": f"{which}-long-{c}", "kind": "long page", "text": text, "names": names})
    return out


def score(docs, spans_of):
    """spans_of(text) -> spans with .start, .end. A name counts as masked only when all of it is covered."""
    miss, total, harm = {}, {}, []
    for d in docs:
        spans = spans_of(d["text"])
        hidden = set().union(*[range(s.start, s.end) for s in spans]) if spans else set()
        for s, e, form in d["names"]:
            for k in (d["kind"], "form " + form):
                total[k] = total.get(k, 0) + 1
                miss[k] = miss.get(k, 0) + (not all(i in hidden or not d["text"][i].isalnum() for i in range(s, e)))
        inside = set().union(*[range(s, e) for s, e, _ in d["names"]])
        harm += [(d["id"], m[0]) for w in set(HARMLESS) for m in re.finditer(rf"(?<!\w){re.escape(w)}(?!\w)", d["text"])
                 if m.start() in hidden and m.start() not in inside]
    return {"missed": {k: f"{miss[k]}/{total[k]}" for k in total}, "harmless_masked": len(harm), "harmless_words": sorted({w for _, w in harm})}
