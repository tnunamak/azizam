import { expect, GLOBAL_STATE_TAG, test } from "./fixtures/isolation";

// The form's unit tests replace the sender, so only a real gateway shows that what the page sends can be saved.
for (const width of [1440, 390]) {
  test(`the owner saves a speech engine's recording settings at ${width}`, { tag: GLOBAL_STATE_TAG }, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const id = `garage-speech-${width}`;
    const session = await (await page.request.get("/admin/api/session")).json();
    const registry = await page.request.get("/admin/api/operator/service-registry");
    const added = await page.request.post("/admin/api/operator/services", {
      headers: { "x-azizam-csrf": session.actor.csrf_token, "if-match": registry.headers().etag },
      data: {
        id, name: `Garage speech ${width}`, base_url: "http://127.0.0.1:18999/v1", protocol: "chunked-stt",
        capabilities: ["audio", "transcriptions"], models: [{ public: `ear-${width}`, upstream: "ear" }],
      },
    });
    expect(added.status(), await added.text()).toBe(201);

    const wav = page.getByRole("checkbox", { name: "Convert recordings to WAV first" });
    const search = page.getByLabel("Search either side of each cut (seconds)");
    const save = page.getByRole("button", { name: "Save long-audio settings" });
    await page.goto(`/engines/?engine=${id}`);
    await expect(wav).not.toBeChecked();
    await wav.check();
    await search.fill("3");
    await save.click();
    await expect(page.getByText("Long-audio settings saved.")).toBeVisible();

    await page.reload();
    await expect(wav).toBeChecked();
    await expect(search).toHaveValue("3");
    await wav.uncheck();
    await save.click();
    await expect(page.getByText("Long-audio settings saved.")).toBeVisible();

    await page.reload();
    await expect(search).toHaveValue("3");
    await expect(wav).not.toBeChecked();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });
}
