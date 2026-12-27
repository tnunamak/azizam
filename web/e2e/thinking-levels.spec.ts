import { expect, GLOBAL_STATE_TAG, test } from "./fixtures/isolation";

// Unit tests replace the sender. Only a real gateway shows that what the page sends is saved, shown again and listed.
test("the owner ticks a chat model's thinking levels on a desktop and clears them on a phone", { tag: GLOBAL_STATE_TAG }, async ({ page }, info) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const id = "garage-chat";
  const session = await (await page.request.get("/admin/api/session")).json();
  const registry = await page.request.get("/admin/api/operator/service-registry");
  const added = await page.request.post("/admin/api/operator/services", {
    headers: { "x-azizam-csrf": session.actor.csrf_token, "if-match": registry.headers().etag },
    data: {
      id, name: "Garage chat", base_url: "http://127.0.0.1:18999/v1", protocol: "openai-compatible",
      capabilities: ["chat"], models: [{ public: "talker-levels", upstream: "talker" }],
    },
  });
  expect(added.status(), await added.text()).toBe(201);

  const levels = page.getByRole("group", { name: "Thinking levels of talker" });
  const level = (name: string) => levels.getByRole("checkbox", { name, exact: true });
  const listed = async () => {
    const list = await (await page.request.get("/me/api/models/catalog")).json();
    return list.models.find((model: { id: string }) => model.id === "talker-levels")?.reasoning_efforts;
  };
  const save = async () => {
    const answer = page.waitForResponse((response) => response.request().method() !== "GET" && response.url().includes(id));
    await page.getByRole("button", { name: "Save changes" }).click();
    expect((await answer).ok()).toBe(true);
  };
  const fits = async (name: string) => {
    await levels.scrollIntoViewIfNeeded();
    await info.attach(name, { body: await page.screenshot({ path: info.outputPath(`${name}.png`) }), contentType: "image/png" });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  };
  await page.goto(`/engines/?engine=${id}`);
  await expect(level("High")).not.toBeChecked();
  await level("High").check();
  await level("Off").check();
  await fits("desktop");
  await save();

  await page.reload();
  await expect(level("High")).toBeChecked();
  await expect(level("Off")).toBeChecked();
  await expect(level("Low")).not.toBeChecked();
  expect(await listed()).toEqual(["none", "high"]);

  await page.setViewportSize({ width: 390, height: 900 });
  await fits("phone");
  await level("High").uncheck();
  await level("Off").uncheck();
  await save();
  await page.reload();
  await expect(level("High")).not.toBeChecked();
  expect(await listed()).toBeUndefined();
});
