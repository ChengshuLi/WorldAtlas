import { sortedLegend } from "./legend-model.js";

export function renderMatches(list, entries, query, makeRow) {
  const needle = query.trim().toLocaleLowerCase();
  list.replaceChildren();
  for (const entry of entries) {
    if (!needle || entry.name.toLocaleLowerCase().includes(needle))
      list.append(makeRow(entry));
  }
  if (list.childElementCount) return list.firstElementChild;
  const empty = document.createElement("div");
  empty.className = "legend-empty";
  empty.textContent = "No matching places.";
  list.append(empty);
  return null;
}

export function bindEntitySearch(modes, choose) {
  const input = document.querySelector("#entity-search");
  const results = document.querySelector("#entity-results");
  const entries = modes.flatMap(mode =>
    sortedLegend(mode.legend).map(({ id, name }) => ({ id, name, mode })),
  );
  let active = null;

  function close() {
    results.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    active = null;
  }

  function activate(option) {
    active?.setAttribute("aria-selected", "false");
    active = option;
    option.setAttribute("aria-selected", "true");
    input.setAttribute("aria-activedescendant", option.id);
  }

  function makeOption({ name, id, mode }) {
    const option = document.createElement("div");
    option.id = `entity-result-${results.childElementCount}`;
    option.setAttribute("role", "option");
    const level = document.createElement("small");
    level.textContent = mode.label;
    option.append(name + " ", level);
    option.addEventListener("pointermove", event => {
      if (event.pointerType === "mouse" && active !== option) activate(option);
    });
    option.addEventListener("click", () => {
      input.value = "";
      close();
      choose(mode, id);
    });
    return option;
  }

  function search() {
    close();
    if (!input.value.trim()) return;
    const first = renderMatches(results, entries, input.value, makeOption);
    results.hidden = false;
    results.scrollTop = 0;
    input.setAttribute("aria-expanded", "true");
    if (first) activate(first);
  }

  input.disabled = false;
  input.addEventListener("input", search);
  input.addEventListener("focus", search);
  input.addEventListener("blur", close);
  // Keep focus on the input until a result is chosen.
  results.addEventListener("mousedown", event => event.preventDefault());
  input.addEventListener("keydown", event => {
    if (event.isComposing) return;
    if (event.key === "Escape" && !results.hidden) {
      event.preventDefault();
      close();
    } else if (event.key === "Enter" && active) {
      event.preventDefault();
      active.click();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (results.hidden) search();
      else if (active) {
        activate(event.key === "ArrowDown"
          ? active.nextElementSibling ?? results.firstElementChild
          : active.previousElementSibling ?? results.lastElementChild);
        active.scrollIntoView({ block: "nearest" });
      }
    }
  });
}
