# Novel No-Screen Ticket Booking Techniques & Roadmap

> **Purpose:** Design specification for extending `voice-trip-planner` with genuinely novel, first-principles techniques built specifically for **no-screen (voice-only) ticket booking**—rather than assembling standard VUI/CRS components.

---

## 1. Real-World Problems Amplified by No-Screen Mode

1. **Silent Homophone & Digit-Swap Corruption + Confirmation Habituation**
   - ASR and human ears both fail on sound-alike destinations (`Goa` vs `Gaya`, `Austin` vs `Boston`), teen/ty numbers (`14` vs `40`, `15` vs `50`), and flight codes (`6E-204` vs `6E-240`).
   - Repeating *"Say yes to confirm"* causes **verbal confirmation blindness**, while speaking a static Voice PIN aloud in public (cabs, airports) leaks credentials.
2. **Price Jumps & Last-Seat Loss During Serial Audio**
   - Visual UIs show 10 options in parallel in milliseconds. Speech is **1D serial** (~140 wpm): hearing 2–3 options and asking one follow-up takes 40–75 seconds—long enough for a scarce seat to sell out or re-price *while TTS is still talking*.
3. **Drip Pricing, Coupled Itinerary Traps & Unreadable Fare Rules**
   - A cheaper base fare that excludes a cabin bag, lands at 01:40 AM (forcing an extra hotel night or late transfer), or carries a 100% cancellation fee looks "cheaper" in raw speech.
   - Users cannot scan a 2D comparison table or 4 pages of fare legalese in audio.
4. **Multi-Turn Mind-Change Drift (No Cart Sidebar)**
   - Travelers backtrack constantly (*"try Tuesday instead... actually keep Monday's flight, switch the hotel, how much is left?"*). Without a visual cart, users lose track of active vs discarded state, penalties, and pending refunds.

---

## 2. Four Novel Techniques

### Technique 1: Phonetic-Risk-Driven Orthogonal Confirmation Locking (PROCL)
* **Prior art boundary:** Speech Sense Disambiguation (guessing from popularity priors) biases against rare routes (`Gaya` -> `Goa`), and echoing `"Gaya?"` fails when both ASR and the listener's ear confuse the same phoneme.
* **Mechanism:**
  1. For each irreversible booking field $f$ (city, date, time, flight code, total), compute **Acoustic Confusion Hazard**:
     $$H(f) = \max_{f' \in \mathcal{N}(f)} \text{PhonSim}(f, f') \times \text{ReversalLoss}(f \to f')$$
     where $\mathcal{N}(f)$ is the catalog neighborhood (`Goa` for `Gaya`, `15<->50`, `06:15<->18:15`) and $\text{ReversalLoss}$ is the penalty/rebooking cost of that mistake.
  2. Select only fields with $H(f) > \tau$ (keeping prompts short).
  3. Project each selected field $f^*$ onto an **Orthogonal Semantic Attribute** $\pi^*(f^*)$ that **maximizes phonetic distance** from all twins $f' \in \mathcal{N}(f^*)$:
     $$\pi^* = \arg\max_{\pi \in \text{Attr}(f^*)} \min_{f' \in \mathcal{N}(f^*)} d_{\text{phon}}\big(\pi(f^*), \pi(f')\big)$$
     *Example:* `Gaya` vs `Goa` -> region (`Bihar` vs beach/West); `06:15` vs `18:15` -> `dawn` vs `evening`; `15 May` vs `50` -> weekday (`Thursday`).
  4. Bind the single-use `approval_token` in `app/approvals.py` to $\pi^*$ instead of `"yes"` (*"Gaya in Bihar, May 15 morning, ₹6,500 — say **Bihar Thursday** to lock"*).

### Technique 2: Smith-Rule Hazard-Decay Spoken Sequencing (HDSS)
* **Prior art boundary:** Static utility ranking (`app/recommend.py`) and scarcity cues exist, but visual UIs never solve playback-order loss because screens render all rows simultaneously.
* **Mechanism:**
  1. Compute each candidate $i$'s **Expected Regret-Decay Rate per second**:
     $$\dot{R}_i = \lambda_i(\text{capacity\_remaining}, \text{velocity}) \times \big(U(\text{next\_best} \setminus \{i\}) - U(i)\big)$$
  2. Schedule spoken presentation order using **Smith's $c/\mu$ ratio**: sort by $\dot{R}_i / T_{\text{TTS}}(i)$ (regret lost per second of synthesized speech) to minimize expected value lost while the user is still listening.
  3. Couple quote/hold TTL to the measured acoustic window ($\sum T_{\text{TTS}} + T_{\text{turn}}$), and release unchosen micro-holds immediately on mid-utterance barge-in or negative constraints (`agent/voice.py`).

### Technique 3: Causal Itinerary Closure + Single-Counterfactual Stress Replay
* **Prior art boundary:** Conversational "Anchor + Critique + Delta" on raw attributes hides non-linear traps (baggage fees, late-night transit, missed check-ins).
* **Mechanism:**
  1. **Causal Closure Cost (pre-speech):** Score every ticket inside the connected trip graph:
     $$\text{TrueCost}(o) = \text{Fare}(o) + \text{ProfileAncillaries}(o) + \text{InducedDownstreamCost}(o \to \text{hotel/transit})$$
  2. **Cliff-First Inversion:** If an option crosses a discontinuous cliff (non-refundable, unprotected self-transfer, missed check-in cutoff), invert the spoken delta so the **cliff is the first 5 words**, not the rupee savings.
  3. **Adversarial Pre-Purchase Stress Replay:** Run 3 deterministic perturbations (+2h delay, +1d shift, -24h cancel) on the candidate itinerary and speak **only the worst-case rupee loss in 1 sentence** (*"If delayed 2 hours, you miss hotel check-in and forfeit ₹1,200; ₹600 extra removes that risk"*).

### Technique 4: Mental-Model Diff Synchronization (MMDS)
* **Prior art boundary:** Informal delta echoes exist in VUI design, and `app/ledger.py` already enforces `available + held + committed + refunds_pending + penalties == initial_budget`.
* **Mechanism:** Track an explicit server-side **Acknowledged Mental-Model Cursor** $M_t$ (what the traveler actually heard and confirmed last). Every spoken update transmits **only** the causal diff $\Delta(M_t \to S_{t+1})$ from $M_t$ to true DB state—never re-reading unchanged items, yet never letting a side effect (like a ₹500 penalty or `refunds_pending`) go unspoken—paired with a **2-number Conservation Beat** (`Spent + Fees` vs `Spendable Left`) and 1-word branch handles (*"Saved Monday as Alpha"*) for screenless multi-tab comparison.

---

## 3. Concrete Integration Roadmap for `voice-trip-planner`

1. **Server-Direct Approval Readback (`app/approvals.py` + `agent/host.py`):**  
   Render `approval.phrase` (and PROCL contrast challenge) **directly from the tool payload to TTS** with a distinct confirmation chime, bypassing LLM paraphrasing on money-moving turns.
2. **PROCL Contrast Tokens in `request_approval`:**  
   Compute `PhonSim` over the 59-city network and date/time pairs so `approval_token` binds to the 2-word orthogonal contrast answer instead of generic `"yes"`.
3. **HDSS + Causal Closure in `app/recommend.py`:**  
   Factor `capacity_remaining` hazard + estimated TTS duration into presentation ordering, and inject a 1-sentence **pre-purchase fragility counterfactual** (reusing `simulate_disruption` collision math) before holding/confirming.
4. **Mic/VAD Barge-In Reclamation (`agent/voice.py`):**  
   Extend keyboard barge-in (`Space`/`Enter`) with energy/VAD mic barge-in so interrupting option 2 mid-sentence immediately prunes/releases micro-holds.
