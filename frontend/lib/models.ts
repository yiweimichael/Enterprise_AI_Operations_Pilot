// The models a user can choose to answer their messages. The backend accepts only these
// names (ChatRequest.model) and maps each to a model ID; every reply names the model ID
// that wrote it (ChatResponse.model).

import type { ModelChoice } from "./api";

export const MODEL_CHOICES: readonly { value: ModelChoice; label: string; hint: string }[] = [
  { value: "opus", label: "Opus", hint: "Most capable, slowest" },
  { value: "sonnet", label: "Sonnet", hint: "Faster, balanced" },
  { value: "haiku", label: "Haiku", hint: "Fastest, lowest cost" },
];

export const DEFAULT_MODEL: ModelChoice = "opus";

// Where the browser remembers the choice between visits.
export const MODEL_STORAGE_KEY = "chat-model";

// A stored value is only trusted if it is still one of the choices.
export function parseModelChoice(value: string | null): ModelChoice {
  return MODEL_CHOICES.find((choice) => choice.value === value)?.value ?? DEFAULT_MODEL;
}

export function choiceLabel(value: ModelChoice): string {
  return MODEL_CHOICES.find((choice) => choice.value === value)?.label ?? value;
}

// "claude-sonnet-5-5" -> "Claude Sonnet 5.5". Any other ID is shown as it is.
export function modelLabel(modelId: string): string {
  const match = /^claude-([a-z]+)-(\d+)(?:-(\d+))?$/.exec(modelId);
  if (!match) return modelId;
  const [, family, major, minor] = match;
  const name = family.charAt(0).toUpperCase() + family.slice(1);
  return `Claude ${name} ${minor ? `${major}.${minor}` : major}`;
}

// The remembered choice, as a store for useSyncExternalStore: the server renders the
// default, and the browser then reads localStorage. A change in another tab is picked
// up through the "storage" event.
const listeners = new Set<() => void>();
// A choice localStorage could not keep (privacy settings), held for this page instead.
let unsaved: ModelChoice | null = null;

export function readModelChoice(): ModelChoice {
  if (unsaved) return unsaved;
  try {
    return parseModelChoice(window.localStorage.getItem(MODEL_STORAGE_KEY));
  } catch {
    return DEFAULT_MODEL;
  }
}

export function saveModelChoice(choice: ModelChoice): void {
  try {
    window.localStorage.setItem(MODEL_STORAGE_KEY, choice);
    unsaved = null;
  } catch {
    unsaved = choice;
  }
  listeners.forEach((listener) => listener());
}

export function subscribeModelChoice(listener: () => void): () => void {
  listeners.add(listener);
  window.addEventListener("storage", listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", listener);
  };
}
