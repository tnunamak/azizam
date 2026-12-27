import { expect, GLOBAL_STATE_TAG, test } from "./fixtures/isolation";

// Unit tests replace the sender. Only a real gateway shows that what the page sends is saved, shown again and listed.
for (const width of [1440, 390]) {
  test(`the owner ticks a chat model's thinking levels at ${width}`, { tag: GLOBAL_STATE_TAG }, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 900 });
    const id = `garage-chat-${width}`;
    const session = await (await page.request.get("/admin/api/session")).json();
    const registry = await page.request.get("/admin/api/operator/service-registry");
    const added = await page.request.post("/admin/api/operator/services", {
      headers: { "x-azizam-csrf": session.actor.csrf_token, "if-match": registry.headers().etag },
      data: {
        id, name: `Garage chat ${width}`, base_url: "http://127.0.0.1:18999/v1", protocol: "openai-compatible",
        capabilities: ["chat"], models: [{ public: `talker-${width}`, upstream: "talker" }],
      },
    });
    expect(added.status(), await added.text()).toBe(201);

    const levels = page.getByRole("group", { name: "Thinking levels of talker" });
    const level = (name: string) => levels.getByRole("checkbox", { name, exact: true });
    const listed = async () => {
      const list = await (await page.request.get("/me/api/models/catalog")).json();
      return list.models.find((model: { id: string }) => model.id === `talker-${width}`)?.reasoning_efforts;
    };
    const save = async () => {
      const answer = page.waitForResponse((response) => response.request().method() !== "GET" && response.url().includes(id));
      await page.getByRole("button", { name: "Save changes" }).click();
      expect((await answer).ok()).toBe(true);
    };
    await page.goto(`/engines/?engine=${id}`);
    await expect(level("High")).not.toBeChecked();
    await level("High").check();
    await level("Off").check();
    await levels.scrollIntoViewIfNeeded();
    await info.attach("thinking-levels", { body: await page.screenshot({ path: info.outputPath("levels.png") }), contentType: "image/png" });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await save();

    await page.reload();
    await expect(level("High")).toBeChecked();
    await expect(level("Off")).toBeChecked();
    await expect(level("Low")).not.toBeChecked();
    expect(await listed()).toEqual(["none", "high"]);

    await level("High").uncheck();
    await level("Off").uncheck();
    await save();
    await page.reload();
    await expect(level("High")).not.toBeChecked();
    expect(await listed()).toBeUndefined();
  });
}
