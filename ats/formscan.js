// Enumerate every answerable form control on the page and tag it with data-bot-id.
// Returns [{bid, kind, inputType, label, required, options, value, optionBids}]
() => {
  let n = 0;
  const tag = (el) => {
    if (!el.dataset.botId) el.dataset.botId = "b" + (++n) + "_" + Math.random().toString(36).slice(2, 6);
    return el.dataset.botId;
  };
  const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
  // document + every open shadow root (ADP / SmartRecruiters / UKG web components keep their inputs in shadow DOM)
  const deepAll = (root, sel) => {
    const out = [...root.querySelectorAll(sel)];
    for (const host of root.querySelectorAll("*")) if (host.shadowRoot) out.push(...deepAll(host.shadowRoot, sel));
    return out;
  };
  const rootOf = (el) => { const r = el.getRootNode(); return r && r.querySelector ? r : document; };
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && st.visibility !== "hidden" && st.display !== "none";
  };
  const CONTAINERS = [
    ".ashby-application-form-field-entry", ".application-question", ".field", ".field-wrapper",
    ".select__container", ".input-wrapper", ".text-input-wrapper", "[class*='question']", "li", "fieldset",
  ].join(",");

  const LABEL_SEL = "legend, .ashby-application-form-question-title, .application-label, label, [class*='label'], [class*='title']";
  const badLabel = (lab) => lab.querySelector("input[type=radio], input[type=checkbox]") ||
    (lab.closest("label") && lab.closest("label").querySelector("input[type=radio], input[type=checkbox]")) ||
    (lab.htmlFor && document.getElementById(lab.htmlFor) && /radio|checkbox/.test(document.getElementById(lab.htmlFor).type || ""));
  const containerLabel = (el) => {
    let c = el.closest(CONTAINERS);
    for (let depth = 0; c && depth < 3; depth++) {
      for (const lab of c.querySelectorAll(LABEL_SEL)) {
        if (!badLabel(lab) && clean(lab.innerText)) return clean(lab.innerText);
      }
      c = c.parentElement && c.parentElement.closest(CONTAINERS);
    }
    return "";
  };
  // label[for=X] where X is an ancestor wrapper (Ashby date pickers)
  const ancestorForLabel = (el) => {
    let a = el.parentElement;
    for (let i = 0; a && i < 4; i++, a = a.parentElement) {
      if (a.id) {
        const lab = rootOf(el).querySelector(`label[for="${CSS.escape(a.id)}"]`);
        if (lab && clean(lab.innerText)) return clean(lab.innerText);
      }
    }
    return "";
  };

  // a <label> sitting as a direct child of a near ancestor, before the input's branch (id-less Ashby school search)
  const siblingLabel = (el) => {
    let branch = el, a = el.parentElement;
    for (let i = 0; a && i < 2; i++, branch = a, a = a.parentElement) {
      for (const lab of a.children) {
        if (lab === branch) break;
        if (lab.tagName === "LABEL" && !lab.querySelector("input, select, textarea") && clean(lab.innerText)) return clean(lab.innerText);
      }
    }
    return "";
  };

  // the one <label> in a small wrapper that holds only this control. Cornerstone links it to an id that no element has
  // (<div data-tag=X><label for=X>First Name*</label>…<input>), so without this all fields get the section heading
  const CONTROLS = "input:not([type=hidden]), select, textarea";
  const ownWrapper = (el) => {
    for (let a = el.parentElement, i = 0; a && i < 5; i++, a = a.parentElement) {
      if (a.querySelectorAll(CONTROLS).length > 1) return null;
      const labs = [...a.querySelectorAll("label")].filter((l) => clean(l.innerText));
      if (labs.length > 1) return null;
      if (labs.length === 1) {
        const lab = labs[0];
        const other = lab.htmlFor && rootOf(el).querySelector(`[id="${CSS.escape(lab.htmlFor)}"]`);
        return other && other !== el && !other.contains(el) ? null : { box: a, text: clean(lab.innerText) };
      }
    }
    return null;
  };

  // nearest text before the element (question text sitting above a radio group / input)
  const precedingText = (el) => {
    let a = el;
    for (let depth = 0; a && depth < 5; depth++, a = a.parentElement) {
      for (let p = a.previousElementSibling; p; p = p.previousElementSibling) {
        if (p.querySelector && p.querySelector("input, select, textarea")) break;
        const t = clean(p.innerText || "");
        if (t.length > 3) return t.slice(0, 300);
      }
    }
    return "";
  };
  // placeholder-only labels ("Please select an option", "Make Selection Here"): the real question is a row above
  const GENERIC_LABEL = /^\*?\s*((please )?(select|choose|make)( an?| one)?( of the)?( selection| options?| value| item)?( here| below)?|no selection|-+ ?select ?-+)\s*\.*$/i;
  const questionAbove = (el) => {
    let a = el;
    for (let depth = 0; a && depth < 8; depth++, a = a.parentElement) {
      for (let p = a.previousElementSibling; p; p = p.previousElementSibling) {
        if (p.querySelector && p.querySelector("input:not([type=hidden]), select, textarea")) return "";
        const lines = (p.innerText || "").split(/\n+/).map(clean)
          .filter((t) => t && t !== "*" && !GENERIC_LABEL.test(t) && !/ is required\.?$/i.test(t));
        // a question followed by a list of choices ("1. Are you one of the following? / U.S. Citizen / …"):
        // the question plus its list is the label
        const qi = lines.map((t) => /\?\s*$/.test(t)).lastIndexOf(true);
        if (qi >= 0 && qi < lines.length - 1) return (lines[qi] + " " + lines.slice(qi + 1).join(" / ")).slice(0, 400);
        // skip bullet-list items (the CC-305 disability list ends with "• Traumatic brain injury")
        const q = lines.filter((t) => !/^([•\-–·*]|\d+[.)])\s/.test(t) || /\?\s*$/.test(t));
        if (q.length) return q[q.length - 1].slice(0, 300);
      }
    }
    return "";
  };
  const machineName = (s) => !s || (/^[\w\-\[\].:]+$/.test(s) && (/\d|_/.test(s) || (/[a-z][A-Z]/.test(s) && s.length >= 15)));

  // placeholder names some UI kits put in aria-label ("checkbox label", "otp-input"): not a real label
  const junkLabel = (t) => /^(checkbox|radio|input|text|field|otp|select|toggle)([ _-]?(label|input|field|box))?$/i.test(clean(t || ""));
  // SmartRecruiters screening questions: the input is 2-4 shadow roots deep and only an outer host component carries the
  // question, as aria-label="Select <question>" or as slotted text. Stops at the first host that says anything, and
  // never uses one that holds several controls (that text would belong to another question).
  const hostText = (el) => {
    const tidy = (t) => clean((t || "").replace(/\*\*/g, "")).replace(/\s*\b\d+\s*\/\s*\d+$/, "");      // "0/200" counter
    let host = el.getRootNode().host;
    for (let i = 0; host && i < 6; i++, host = host.getRootNode().host || (host.parentElement && host.parentElement.closest("sr-question-field-select, sr-question-field-text, sr-question-field-textarea"))) {
      if (deepAll(host, CONTROLS).length + (host.shadowRoot ? deepAll(host.shadowRoot, CONTROLS).length : 0) > 1) return "";
      const aria = tidy(host.getAttribute("aria-label")).replace(/^select\s+(?=\S)/i, "");
      if (/[a-z]{2}/i.test(aria) && !junkLabel(aria)) return aria.slice(0, 400);
      const t = tidy(host.innerText);
      if (/[a-z]{2}/i.test(t)) return t.slice(0, 400);
    }
    return "";
  };
  // a label that is only a required mark ("*") names nothing: ask the outer components instead
  const labelFor = (el) => {
    const t = ownLabel(el);
    if (/[^\s*✱:]/.test(t)) return t;
    const h = hostText(el);
    return h ? h + (t ? " *" : "") : t;
  };
  const ownLabel = (el) => {
    const by = el.getAttribute("aria-labelledby");
    if (by) {
      const t = by.split(/\s+/).map((id) => rootOf(el).querySelector(`[id="${CSS.escape(id)}"]`) || document.getElementById(id)).filter(Boolean).map((x) => x.innerText).join(" ");
      if (clean(t)) return clean(t);
    }
    if (el.labels && el.labels.length && clean(el.labels[0].innerText)) return clean(el.labels[0].innerText);
    if (el.getAttribute("aria-label") && !junkLabel(el.getAttribute("aria-label"))) return clean(el.getAttribute("aria-label"));
    const wrap = el.closest("label");
    if (wrap && clean(wrap.innerText)) return clean(wrap.innerText);
    const anc = ancestorForLabel(el);
    if (anc) return anc;
    const sib = siblingLabel(el);
    if (sib) return sib;
    const own = ownWrapper(el);
    if (own) return own.text;
    const cl = containerLabel(el);
    if (cl) return cl;
    // inside a web component: the host element usually carries the label (<sdf-input label="Email Address">)
    const host = el.getRootNode() && el.getRootNode().host;
    if (host) {
      const hl = host.getAttribute("label") || host.getAttribute("aria-label") || host.getAttribute("placeholder");
      if (clean(hl)) return clean(hl);
      if (host.id) { const l = document.querySelector(`label[for="${CSS.escape(host.id)}"]`); if (l && clean(l.innerText)) return clean(l.innerText); }
    }
    return clean(el.getAttribute("placeholder")) || clean(el.name);
  };

  const isRequired = (el, label) => {
    if (el.required || el.getAttribute("aria-required") === "true") return true;
    if (/[*✱]\s*$|^\s*[*✱]|\(required\)/i.test(label)) return true;
    // Oracle Recruiting Cloud: the field's own label carries input-row__label--required only when it is required
    const own = el.id && rootOf(el).querySelector(`label[for="${CSS.escape(el.id)}"]`);
    if (own && /input-row__label/.test(own.className)) return own.classList.contains("input-row__label--required");
    // a field with its own wrapper is judged by that wrapper, not by a neighbour's "required" mark in the same section
    const mine = ownWrapper(el);
    if (mine && mine.text === clean(label) && containerLabel(el) !== mine.text) return !!mine.box.closest(".is-required, .required");
    const c = el.closest(CONTAINERS);
    return !!(c && (c.classList.contains("required") || c.querySelector(".required, [class*='required']")));
  };
  const stripMarks = (s) => clean(s.replace(/[*✱]/g, "").replace(/\(required\)/i, ""));

  const out = [];
  const seenGroups = new Set();
  const form = document;

  // anti-bot honeypots ("beecatcher", "leave this blank") must never be filled
  const honeypot = (el) => /beecatcher|honeypot|hp[_-]?field|leave (this )?(field )?(blank|empty)/i.test(
    [el.id, el.name, el.dataset.automationId, el.getAttribute("aria-label"), el.className].join(" ")) ||
    (el.getBoundingClientRect().width < 4 && el.getBoundingClientRect().height < 4 && el.type !== "file" && el.type !== "radio" && el.type !== "checkbox");

  deepAll(document, "input, textarea, select").forEach((el) => {
    if (honeypot(el)) return;
    const type = (el.getAttribute("type") || (el.tagName === "TEXTAREA" ? "textarea" : el.tagName === "SELECT" ? "select" : "text")).toLowerCase();
    if (["hidden", "submit", "button", "image", "reset", "password", "search"].includes(type)) return;
    if (el.disabled || (el.readOnly && type !== "file" && el.getAttribute("role") !== "combobox")) return;
    if (type !== "file" && type !== "radio" && type !== "checkbox" && !visible(el)) return;
    // react-select's hidden "requiredInput" twins and other aria-hidden helpers
    if (type !== "file" && (el.getAttribute("aria-hidden") === "true" || (el.tabIndex === -1 && getComputedStyle(el).opacity === "0"))) return;

    if (type === "radio" || type === "checkbox") {
      let name = el.name || el.id;
      let group = el.name ? [...rootOf(el).querySelectorAll(`input[type=${type}][name="${CSS.escape(el.name)}"]`)] : [el];
      // Ashby-style groups: each checkbox has its own name but they share a question container
      const qbox = el.closest(".ashby-application-form-field-entry, fieldset, [role=group]");
      if (group.length === 1 && qbox) {
        const sib = [...qbox.querySelectorAll(`input[type=${type}]`)];
        if (sib.length > 1) { group = sib; name = "grp:" + tag(qbox); }
      }
      if (group.length > 1 || type === "radio") {
        if (seenGroups.has(name)) return;
        seenGroups.add(name);
        if (group.every((g) => !clean((g.labels && g.labels[0] && g.labels[0].innerText) || (g.closest("label") && g.closest("label").innerText) || g.value || ""))) return;
        const optLabel = (r) => clean((r.labels && r.labels[0] && r.labels[0].innerText) || (r.closest("label") && r.closest("label").innerText) ||
                                       (r.nextElementSibling && r.nextElementSibling.innerText) || r.value);
        const fs = el.closest("fieldset");
        const consent = el.closest("[class*='consent']");
        const consentItem = consent && el.closest("li");
        const consentLabel = consent ? "Text message consent (" + clean((consentItem && consentItem.querySelector("p") || {}).innerText || "SMS") + ")" : "";
        // ARIA radiogroup wrapper naming its question (Oracle: <div role=radiogroup aria-labelledby=Q-label>)
        const rg = el.closest("[role=radiogroup]");
        const rgLab = rg && ((rg.getAttribute("aria-labelledby") || "").split(/\s+/).map((id) => document.getElementById(id))
                              .filter(Boolean).map((e) => clean(e.innerText || e.textContent)).join(" ") || clean(rg.getAttribute("aria-label") || ""));
        let rawLabel = consentLabel || (fs && fs.querySelector("legend") && clean(fs.querySelector("legend").innerText)) || rgLab || containerLabel(el) || name;
        // e.g. UKG "MultipleChoiceResponse0", ClearCompany "future-consideration": the input's name is not a question
        if (machineName(rawLabel) || rawLabel === el.name) rawLabel = precedingText(el) || rawLabel;
        out.push({
          bid: tag(el), kind: type === "radio" ? "radio" : "checkbox_group", inputType: type,
          label: stripMarks(rawLabel), required: group.some((g) => g.required) || isRequired(el, rawLabel),
          options: group.map(optLabel), optionBids: group.map(tag), value: group.filter((g) => g.checked).map(optLabel).join("|"),
        });
        return;
      }
      const cont = el.closest(CONTAINERS);
      if (!visible(el) && cont && [...cont.querySelectorAll("button")].some((b) => /^(yes|no)$/i.test(clean(b.innerText)))) return;
      let raw = labelFor(el);
      if (!clean(raw) || machineName(raw)) {   // unlabeled consent boxes: use the sentence beside them
        const box = el.parentElement && el.parentElement.parentElement;
        raw = clean((box && box.innerText) || "").slice(0, 300) || precedingText(el) || raw;
      }
      // a lone box labelled just "Yes" / "I agree": the question is the text around it
      // ("I understand that this position requires me to work on-site. * [ ] Yes")
      if (/^\s*(yes|i agree|agree|i understand|i acknowledge|confirm)\s*\.?\s*$/i.test(raw || "")) {
        const fsq = el.closest("fieldset");
        const q = clean(((fsq && fsq.querySelector("legend")) || {}).innerText || "") || containerLabel(el) || precedingText(el) || "";
        if (q && clean(q).toLowerCase() !== clean(raw).toLowerCase()) raw = clean(q).replace(/\s*\*?\s*(yes|i agree)\s*$/i, "") + " — " + clean(raw);
      }
      if (/^\s*(checkbox|radio)?\s*label\s*$/i.test(raw || "") || !clean(raw)) {      // web component: label is the host's slotted text
        // walk up through shadow hosts: a privacy / terms container (never a cookie banner) gives the checkbox its meaning
        let a = el, hit = "";
        for (let i = 0; a && i < 14; i++) {
          const idc = ((a.id || "") + " " + (typeof a.className === "string" ? a.className : "")).toLowerCase();
          if (/cookie|onetrust|consent-banner|ot-sdk/.test(idc)) break;
          const m = idc.match(/privacy[-_ ]?(policy|notice|statement)?|terms[-_ ]?(and|&)?[-_ ]?conditions|terms[-_ ]of[-_ ]use/);
          if (m) { hit = m[0].replace(/[-_]/g, " "); break; }
          a = a.parentElement || (a.getRootNode && a.getRootNode().host) || null;
        }
        if (hit) raw = `I accept the ${hit} (required)`;
      }
      out.push({ bid: tag(el), kind: "checkbox", inputType: type, label: stripMarks(raw), required: isRequired(el, raw),
                 options: [], value: el.checked ? "on" : "" });
      return;
    }

    let raw = labelFor(el);
    if (machineName(raw) || /^(select|choose)( an?| one)?( option| country| state)?\.*$/i.test(raw)) raw = precedingText(el) || raw;
    if (GENERIC_LABEL.test(raw)) raw = questionAbove(el) || raw;
    let kind = type === "textarea" ? "textarea" : type === "select" ? "select" : type === "file" ? "file" : "text";
    if (kind === "text" && (el.getAttribute("role") === "combobox" || el.getAttribute("aria-autocomplete") === "list")) kind = "combobox";
    // Workday multiselect prompts ('Search' box: How Did You Hear, Country Phone Code, School, ...) are pickers, not text boxes
    if (kind === "text" && (el.getAttribute("data-uxi-widget-type") === "selectinput" || el.getAttribute("data-automation-id") === "searchBox")) kind = "combobox";
    const field = { bid: tag(el), kind, inputType: type, label: stripMarks(raw), required: isRequired(el, raw), options: [], value: "" };
    // the box itself only takes a short number ("4.0", not "4.0/4.0")
    if (kind === "text") field.numeric = /^(decimal|numeric)$/i.test(el.getAttribute("inputmode") || "") || (el.maxLength > 0 && el.maxLength < 7) ||
      /^\D*\d(\.\d+)?$/.test(el.getAttribute("placeholder") || "") || !!el.getAttribute("pattern");
    if (kind === "select") {
      field.options = [...el.options].filter((o) => o.value !== "").map((o) => clean(o.text));
      field.value = el.value ? clean(el.options[el.selectedIndex].text) : "";
      const MONTHS = /^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)/i;
      if (field.options.length >= 12 && field.options.every((o) => MONTHS.test(o)) && !/month/i.test(field.label)) field.label += " month";
      else if (field.options.length > 3 && field.options.every((o) => /^(19|20)\d\d$/.test(o)) && !/year/i.test(field.label)) field.label += " year";
    } else if (kind === "file") {
      field.value = el.files && el.files.length ? el.files[0].name : "";
      if (/^file-input$/i.test(field.label)) {      // BambooHR: every upload box has this name; the hidden field next to it says which it is
        for (let b = el.parentElement; b && b.querySelectorAll("input[type=file]").length === 1; b = b.parentElement) {
          const h = b.querySelector("input[type=hidden][name$=FileId]");
          if (h) { field.label = h.name.startsWith("resume") ? "Resume" : h.name.startsWith("coverLetter") ? "Cover Letter" : field.label; break; }
        }
      }
      if (!field.label || /^(file|upload|attach)/i.test(field.label)) field.label = stripMarks(containerLabel(el) || field.label);
      // the small box around this one input (Oracle puts Resume / Cover Letter / Other slots under one section heading)
      let a = el.parentElement, ctx = "";
      for (let i = 0; a && i < 6; i++, a = a.parentElement) {
        const t = clean(a.innerText || "");
        if (t.length > 160) break;
        if (t) ctx = t;
      }
      field.ctx = [ctx, el.id, el.name, el.getAttribute("aria-label") || ""].join(" | ").slice(0, 240);
      // the question this upload box answers (Workday prints "Please upload your unofficial transcript…" above a bare
      // "Drop files here" box): first text of the nearest larger container, so a transcript slot isn't taken for the résumé
      let b = el.parentElement, near = "";
      for (let i = 0; b && i < 10; i++, b = b.parentElement) {
        const t = clean(b.innerText || "");
        if (t.length > 160) { near = t.slice(0, 300); break; }
      }
      field.near = near;
    } else if (kind === "combobox") {
      // the shown value of THIS select: nearest single-value walking up from the input (react-select keeps it 1-3
      // levels up); never another widget's value (Paylocity wraps Country and Address Line 1 in one container)
      const SV = "[class*='single-value'], [class*='singleValue']";
      let single = null;
      for (let n = el.parentElement, i = 0; n && i < 4 && !single; n = n.parentElement, i++) {
        if (n.querySelectorAll("input:not([type=hidden])").length > 1) break;
        single = n.querySelector(SV);
      }
      if (!single) {
        const sc = el.closest("[class*='container'], .select-shell, .select");
        if (sc && sc.querySelectorAll("input:not([type=hidden])").length === 1) single = sc.querySelector(SV);
      }
      field.value = clean(single ? single.innerText : el.value);
      if (/^(select|choose|please select|--)\b/i.test(field.value)) field.value = "";
    } else {
      field.value = el.value || "";
    }
    out.push(field);
  });

  // react-widgets dropdowns (Paylocity): <div role=combobox class="rw-dropdownlist" data-for="School Type">--</div>
  deepAll(document, "div[role=combobox].rw-dropdownlist, div[role=combobox][aria-owns]:not(:has(input))").forEach((el) => {
    if (!visible(el) || el.getAttribute("aria-disabled") === "true") return;
    let raw = el.getAttribute("data-for") || labelFor(el) || precedingText(el);
    const ff = el.closest("[class*='form-group'], [class*='field'], fieldset");
    const q = ff && ff.querySelector("label, legend");
    if (q && clean(q.innerText).length > clean(raw).length) raw = clean(q.innerText);
    const shown = clean((el.querySelector(".rw-input, [class*='value']") || el).innerText);
    out.push({ bid: tag(el), kind: "combobox", inputType: "listbutton", label: stripMarks(raw),
               required: isRequired(el, raw) || /\(required\)|\brequired\b/i.test(raw) || el.getAttribute("aria-required") === "true",
               options: [], value: /^(select|choose|--|please select|-+)\b|^-*$/i.test(shown) ? "" : shown });
  });

  // Workday-style dropdowns: <button aria-haspopup="listbox">Select One</button>
  deepAll(document, "button[aria-haspopup='listbox']").forEach((el) => {
    // (no botId check: the page is re-scanned every pass and an already-tagged dropdown must still be reported)
    if (!visible(el) || el.disabled || el.closest("[data-automation-id='utilityMenu'], header, nav")) return;
    let raw = labelFor(el);
    // Workday application questions: the button's own label is just "Select One Required"; the question text is the
    // field container's <label>/legend or the text right before it
    const shownNow = clean(el.innerText);
    const bare = clean(raw.replace(/\s*\brequired\s*$/i, ""));
    if (!raw || /^(select one|select|choose)\b/i.test(raw) || (shownNow && bare.toLowerCase() === shownNow.toLowerCase())) {
      const ff = el.closest("[data-automation-id^='formField'], [data-fkit-id], fieldset");
      const q = ff && ff.querySelector("label, legend, [data-automation-id='richText'], p");
      raw = clean((q && q.innerText) || "") || precedingText(el) || raw;
    }
    const shown = clean(el.innerText);
    out.push({ bid: tag(el), kind: "combobox", inputType: "listbutton", label: stripMarks(raw),
               required: isRequired(el, raw) || /\brequired\b/i.test(el.getAttribute("aria-label") || ""), options: [],
               value: /^(select one|select|choose|--|please select)/i.test(shown) ? "" : shown });
  });

  // ARIA pill radiogroups (Oracle Recruiting Cloud "cx-select-pills": <ul role=radiogroup aria-label=Q> of
  // <button role=radio aria-checked>): single choice, answered by clicking the pill
  // option text: inside the pill (Oracle) or in the element named by aria-labelledby (SuccessFactors radios)
  const pillText = (b) => clean(b.innerText) || clean((b.getAttribute("aria-labelledby") || "").split(/\s+/)
      .map((id) => (document.getElementById(id) || {}).innerText || "").join(" ")) || clean(b.getAttribute("aria-label") || "");
  document.querySelectorAll("[role=radiogroup]").forEach((g) => {
    if (!visible(g)) return;
    const pills = [...g.querySelectorAll("[role=radio]")].filter((b) => b.tagName !== "INPUT" && visible(b));
    if (pills.length < 2) return;
    let raw = clean(g.getAttribute("aria-label") || "");
    const by = g.getAttribute("aria-labelledby");
    if (!raw && by) raw = clean(by.split(/\s+/).map((id) => (document.getElementById(id) || {}).innerText || "").join(" "));
    if (!raw) raw = containerLabel(g) || precedingText(g);
    const row = g.closest(".input-row");
    const required = !!(row && row.querySelector(".input-row__label--required-star, .input-row__label--required")) ||
                     g.getAttribute("aria-required") === "true" || /[*✱]/.test(raw);
    out.push({ bid: tag(g), kind: "yesno", inputType: "pills", label: stripMarks(raw), required,
               options: pills.map(pillText), optionBids: pills.map(tag),
               value: pills.filter((b) => b.getAttribute("aria-checked") === "true").map(pillText).join("") });
  });

  // Oracle multi-select pills (".cx-multi-select-pills": <ul role=list aria-label=Q> of <button> pills with a "+" icon).
  // Answered with one pill; a selected pill gets a "--selected"/"--active" class (clicking it again removes it).
  const pillOn = (b) => /selected|active|checked/i.test(b.className) || b.getAttribute("aria-pressed") === "true" || b.getAttribute("aria-checked") === "true";
  document.querySelectorAll(".cx-multi-select-pills ul.cx-select-pills-container, .cx-multi-select-pills ul[role=list]").forEach((g) => {
    if (!visible(g)) return;
    const pills = [...g.querySelectorAll("button")].filter(visible);
    if (pills.length < 2) return;
    const raw = clean(g.getAttribute("aria-label") || "") || containerLabel(g) || precedingText(g);
    const row = g.closest(".input-row");
    const required = !!(row && row.querySelector(".input-row__label--required-star, .input-row__label--required")) || /[*✱]/.test(raw);
    out.push({ bid: tag(g), kind: "yesno", inputType: "multipills", label: stripMarks(raw), required,
               options: pills.map(pillText), optionBids: pills.map(tag),
               value: pills.filter(pillOn).map(pillText).join("|") });
  });

  // Ashby-style Yes/No button pairs
  document.querySelectorAll("div").forEach((d) => {
    const btns = [...d.querySelectorAll(":scope > button")];
    if (btns.length !== 2) return;
    const texts = btns.map((b) => clean(b.innerText).toLowerCase());
    if (texts[0] !== "yes" || texts[1] !== "no" || !visible(d)) return;
    const raw = containerLabel(d);
    out.push({ bid: tag(d), kind: "yesno", inputType: "buttons", label: stripMarks(raw), required: /[*✱]/.test(raw) || isRequired(d, raw),
               options: ["Yes", "No"], optionBids: btns.map(tag),
               value: btns.filter((b) => /active|selected|checked/i.test(b.className) || b.getAttribute("aria-pressed") === "true").map((b) => clean(b.innerText)).join("") });
  });
  // the form section each field sits in ("Previous Employment", "Education", "Work Experience" …): the nearest
  // heading-like element before it, walking up the tree (used to tell an employment 'City' from the address 'City')
  const HEAD = "h1, h2, h3, h4, h5, legend, [role=heading], .sectionHeader, [class*=sectionTitle i], [class*=section-title i], button[aria-expanded], " +
               "spl-typography-title";
  // walks out of shadow roots too (SmartRecruiters keeps each field inside nested web components)
  const parentOf = (a) => a.parentElement || (a.parentNode && a.parentNode.host) || null;
  const sectionOf = (el) => {
    for (let a = el, depth = 0; a && depth < 14; depth++, a = parentOf(a)) {
      for (let p = a.previousElementSibling, k = 0; p && k < 40; p = p.previousElementSibling, k++) {
        const h = p.matches && p.matches(HEAD) ? p : (p.querySelectorAll ? [...p.querySelectorAll(HEAD)].pop() : null);
        const t = h && clean(h.innerText || "");
        if (t && t.length < 120) return t;
      }
    }
    return "";
  };
  const byBid = new Map(deepAll(document, "[data-bot-id]").map((e) => [e.dataset.botId, e]));
  for (const f of out) {
    const el = byBid.get(f.bid);
    f.section = el ? sectionOf(el) : "";
  }
  return out;
}
