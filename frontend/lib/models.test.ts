// The model choices, the label a reply's model is shown with, and the remembered choice.

import { afterEach, describe, expect, it, vi } from "vitest";

import {
  DEFAULT_MODEL,
  MODEL_CHOICES,
  MODEL_STORAGE_KEY,
  choiceLabel,
  modelLabel,
  parseModelChoice,
  readModelChoice,
  saveModelChoice,
  subscribeModelChoice,
} from "./models";

describe("MODEL_CHOICES", () => {
  it("offers exactly the names the backend accepts, starting from Opus", () => {
    expect(MODEL_CHOICES.map((choice) => choice.value)).toEqual(["opus", "sonnet", "haiku"]);
    expect(DEFAULT_MODEL).toBe("opus");
  });
});

describe("parseModelChoice", () => {
  it("keeps a stored choice that is still offered", () => {
    expect(parseModelChoice("haiku")).toBe("haiku");
  });

  it("falls back to the default for anything else", () => {
    for (const stored of [null, "", "Haiku", "claude-haiku-5-5", "fable"]) {
      expect(parseModelChoice(stored)).toBe(DEFAULT_MODEL);
    }
  });
});

describe("choiceLabel", () => {
  it("names each choice", () => {
    expect(MODEL_CHOICES.map((choice) => choiceLabel(choice.value))).toEqual([
      "Opus",
      "Sonnet",
      "Haiku",
    ]);
  });
});

describe("modelLabel", () => {
  it("turns a Claude model ID into its name", () => {
    expect(modelLabel("claude-opus-5-5")).toBe("Claude Opus 5.5");
    expect(modelLabel("claude-sonnet-5-5")).toBe("Claude Sonnet 5.5");
    expect(modelLabel("claude-haiku-5-5")).toBe("Claude Haiku 5.5");
    expect(modelLabel("claude-opus-5")).toBe("Claude Opus 5");
  });

  it("shows any other ID as it is", () => {
    expect(modelLabel("fake-llm-v1")).toBe("fake-llm-v1");
  });
});

// The tests run in Node, so the browser's window and localStorage are stubbed.
function browser({ storageWorks = true } = {}) {
  const stored = new Map<string, string>();
  const refuse = () => {
    throw new Error("storage is disabled");
  };
  vi.stubGlobal("window", {
    localStorage: {
      getItem: storageWorks ? (key: string) => stored.get(key) ?? null : refuse,
      setItem: storageWorks ? (key: string, value: string) => stored.set(key, value) : refuse,
    },
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  });
  return stored;
}

describe("the remembered choice", () => {
  afterEach(() => {
    // Leave no unsaved choice behind for the next test.
    browser();
    saveModelChoice(DEFAULT_MODEL);
    vi.unstubAllGlobals();
  });

  it("starts at the default and remembers a choice in localStorage", () => {
    const stored = browser();
    expect(readModelChoice()).toBe(DEFAULT_MODEL);

    saveModelChoice("sonnet");

    expect(stored.get(MODEL_STORAGE_KEY)).toBe("sonnet");
    expect(readModelChoice()).toBe("sonnet");
  });

  it("tells subscribers about a change, until they unsubscribe", () => {
    browser();
    const listener = vi.fn();
    const unsubscribe = subscribeModelChoice(listener);

    saveModelChoice("haiku");
    unsubscribe();
    saveModelChoice("opus");

    expect(listener).toHaveBeenCalledTimes(1);
  });

  it("keeps a choice for the page when storage refuses it", () => {
    browser({ storageWorks: false });

    saveModelChoice("haiku");

    expect(readModelChoice()).toBe("haiku");
  });

  it("ignores a stored value that is not a choice", () => {
    const stored = browser();
    stored.set(MODEL_STORAGE_KEY, "claude-fable-5-2");

    expect(readModelChoice()).toBe(DEFAULT_MODEL);
  });
});
