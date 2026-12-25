import type * as Api from "@/api-schema";
// @vitest-environment happy-dom
import "fake-indexeddb/auto";
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { fakeApi, localized, resolveTexts, type FakeApi } from "../../../utils/fake-api";
import {
  chooseOption,
  openAdvanced,
  renderWithOwner,
  resetOfflineDb,
  selectedOption,
  testToken,
} from "../../../utils/query-test-utils";
import type { Area, Location, Stay, Trip, Visit } from "@/api-types";
import { visitWhen } from "@/lib/labels";
import {
  agendaRow,
  ensurePlanApi,
  getAgendaRow,
  PlanHarness,
  queryAgendaRow,
  startNew,
} from "../../../utils/plan-test-utils";
import { overnights } from "@/features/trips/visits/model";

const auth = vi.hoisted(() => ({ session: null as { accessToken: string } | null }));
vi.mock("@/app/providers/auth-context", () => ({ useAuth: () => auth }));

const area = (
  id: string,
  label: string,
  latitude: number | null = null,
  longitude: number | null = null,
): Area => ({
  id,
  visibility: "private",
  label,
  translation_freshness: {},
  label_nl: label,
  label_en: null,
  local_name: null,
  country_code: "TW",
  region: null,
  latitude,
  longitude,
  timezone: null,
});
const taipei = area("taipei", "Taipei", 25.03, 121.56),
  tainan = area("tainan", "Tainan");
const spring = {
  id: "spring",
  area_id: "taipei",
  label: null,
  visibility: "private",
  display_name: "Beitou Hot Spring, 12 Guangming Road",
  locality: "Taipei",
  latitude: 25.13,
  longitude: 121.5,
} as unknown as Location;
const trip: Trip = {
  owner_subject: "owner-1",
  content_language: "nl",
  cover_derivative_id: null,
  cover_url: null,
  summary_html: null,
  id: "trip",
  title: "Exampleland",
  translation_freshness: {},
  title_nl: "Exampleland",
  title_en: null,
  summary: null,
  summary_nl: null,
  summary_en: null,
  starts_on: "2054-11-16",
  ends_on: "2054-11-28",
  travel_updates: [],
};
const visit = (id: string, overrides: Partial<Visit> = {}): Visit =>
  localized({
    id,
    area: taipei,
    location: null,
    title: null,
    translation_freshness: {},
    title_nl: null,
    title_en: null,
    kind: null,
    status: "planned",
    starts_on: null,
    ends_on: null,
    start_time: null,
    end_time: null,
    notes: null,
    summary: null,
    summary_nl: null,
    summary_en: null,
    visibility: "private",
    share_time: false,
    share_date_precision: "month",
    notes_html: null,
    summary_html: null,
    possible_route_duplicates: [],
    ...overrides,
  });
const stay = {
  id: "s1",
  check_in_date: "2054-11-16",
  check_out_date: "2054-11-20",
  status: "confirmed",
  property_name: "Hotel Royal",
  location: {},
  area: taipei,
} as unknown as Stay;

let api: FakeApi;
function seed(visits: Visit[] = []) {
  api = fakeApi()
    .collection<Api.VisitResponse>("/api/trips/trip/visits", visits, {
      create: (body, count) =>
        visit(`new-${count}`, {
          title: (body.title_nl as string | null) ?? null,
          title_nl: (body.title_nl as string | null) ?? null,
          starts_on: (body.starts_on as string | null) ?? null,
          start_time: (body.start_time as string | null) ?? null,
          share_time: Boolean(body.share_time),
          area: body.area_id === "tainan" ? tainan : taipei,
          location:
            body.location &&
            (body.location as { existing_location_id?: string }).existing_location_id
              ? spring
              : null,
        }),
      update: (row, body) => resolveTexts({ ...row, ...body }),
    })
    .collection<Api.AreaResponse>("/api/trips/trip/areas", [taipei, tainan])
    .collection<Api.LocationResponse>("/api/trips/trip/locations", [spring])
    .collection<Api.StayResponse>("/api/trips/trip/stays", [stay])
    .on<Api.RouteReference[]>("POST", /\/api\/trips\/trip\/visits\/route-check$/, () => []);
  ensurePlanApi(api);
}
beforeEach(() => {
  auth.session = { accessToken: testToken() };
});
afterEach(async () => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  expect(api.unexpected).toEqual([]);
  await resetOfflineDb();
});

/** Opens the form once the areas and locations it lists have arrived, leaving "Waar" open on them. */
const openNew = async () => {
  await startNew("Nieuw bezoek");
  fireEvent.keyDown(await screen.findByRole("combobox", { name: "Waar" }), { key: "ArrowDown" });
  await screen.findByRole("option", { name: "Tainan (heel gebied)" });
};

it("needs only a place, and says so when there is none", async () => {
  seed();
  renderWithOwner(<PlanHarness trip={trip} />);
  await openNew();
  fireEvent.click(screen.getByRole("button", { name: "Bezoek toevoegen" }));
  await screen.findByText("Kies waar het bezoek is: een gebied of een locatie.");
  expect(api.count("POST /api/trips/trip/visits")).toBe(0);

  chooseOption("Waar", "Tainan (heel gebied)");
  fireEvent.click(screen.getByRole("button", { name: "Bezoek toevoegen" }));
  await agendaRow("Bezoek: Tainan");
  expect(api.lastBody("POST /api/trips/trip/visits")).toMatchObject({
    area_id: "tainan",
    location: null,
    starts_on: null,
    start_time: null,
    share_time: false,
  });
});

it("takes a location from the nested list, a time on a day, and keeps the time private by default", async () => {
  seed();
  renderWithOwner(<PlanHarness trip={trip} />);
  await openNew();
  const stationOption = screen.getByRole("option", { name: "Beitou Hot Spring" });
  expect(stationOption.closest("[role=group]")?.textContent).toContain("Taipei");
  chooseOption("Waar", "Beitou Hot Spring");
  fireEvent.change(screen.getByLabelText("Titel (optioneel)"), { target: { value: "Warme bron" } });

  // A time belongs to a day.
  expect((screen.getByLabelText("Begintijd (optioneel)") as HTMLInputElement).disabled).toBe(true);
  fireEvent.change(screen.getByLabelText("Eerste dag (optioneel)"), {
    target: { value: "2054-11-21" },
  });
  fireEvent.change(screen.getByLabelText("Begintijd (optioneel)"), { target: { value: "18:30" } });
  fireEvent.change(screen.getByLabelText("Eindtijd (optioneel)"), { target: { value: "21:00" } });
  // Showing the time is an advanced choice: closed, and off, by default.
  expect(screen.getByRole("button", { name: /^Geavanceerd/ }).getAttribute("aria-expanded")).toBe(
    "false",
  );
  openAdvanced();
  expect(
    screen
      .getByRole("checkbox", { name: /Toon de tijd aan bezoekers/ })
      .getAttribute("aria-checked"),
  ).toBe("false");
  fireEvent.click(screen.getByRole("button", { name: "Bezoek toevoegen" }));
  await agendaRow("Bezoek: Warme bron");
  expect(api.lastBody("POST /api/trips/trip/visits")).toMatchObject({
    title_nl: "Warme bron",
    location: { existing_location_id: "spring" },
    starts_on: "2054-11-21",
    ends_on: null,
    start_time: "18:30",
    end_time: "21:00",
    share_time: false,
    // A new visit follows the audience's date precision.
    share_date_precision: null,
  });
});

it("chooses to show the time to visitors", async () => {
  seed();
  renderWithOwner(<PlanHarness trip={trip} />);
  await openNew();
  chooseOption("Waar", "Taipei (heel gebied)");
  fireEvent.change(screen.getByLabelText("Eerste dag (optioneel)"), {
    target: { value: "2054-11-21" },
  });
  fireEvent.change(screen.getByLabelText("Begintijd (optioneel)"), { target: { value: "10:00" } });
  openAdvanced();
  chooseOption("Datums voor bezoekers", "Volledige datums");
  fireEvent.click(screen.getByRole("checkbox", { name: /Toon de tijd aan bezoekers/ }));
  fireEvent.click(screen.getByRole("button", { name: "Bezoek toevoegen" }));
  await waitFor(() =>
    expect(api.lastBody("POST /api/trips/trip/visits")).toMatchObject({
      share_time: true,
      share_date_precision: "day",
      start_time: "10:00",
    }),
  );
});

it("hints, without blocking, that a visit restates an existing route", async () => {
  seed([
    visit("v1", {
      title: "Vertrek EX101",
      starts_on: "2054-11-16",
      possible_route_duplicates: [{ id: "r1", title: "Schiphol → Taoyuan" }],
    }),
    visit("v2", { title: "Lunch", starts_on: "2054-11-16" }),
  ]);
  renderWithOwner(<PlanHarness trip={trip} />);
  const notes = await screen.findAllByRole("note");
  expect(notes).toHaveLength(1);
  expect(notes[0].textContent).toContain("Schiphol → Taoyuan");
});

it("warns before saving when the draft visit restates a route, and never blocks the save", async () => {
  seed();
  api.on<Api.RouteReference[]>("POST", /\/api\/trips\/trip\/visits\/route-check$/, (body) =>
    (body as { title: string }).title === "Vertrek EX101"
      ? [{ id: "r1", title: "Schiphol → Taoyuan" }]
      : [],
  );
  renderWithOwner(<PlanHarness trip={trip} />);
  await openNew();
  chooseOption("Waar", "Taipei (heel gebied)");
  fireEvent.change(screen.getByLabelText("Eerste dag (optioneel)"), {
    target: { value: "2054-11-16" },
  });
  fireEvent.change(screen.getByLabelText("Titel (optioneel)"), { target: { value: "Lunch" } });
  await waitFor(() =>
    expect(api.lastBody("POST /api/trips/trip/visits/route-check")).toMatchObject({
      title: "Lunch",
    }),
  );
  expect(screen.queryByRole("note")).toBeNull();

  fireEvent.change(screen.getByLabelText("Titel (optioneel)"), {
    target: { value: "Vertrek EX101" },
  });
  expect((await screen.findByRole("note", undefined, { timeout: 2000 })).textContent).toContain(
    "Schiphol → Taoyuan",
  );
  expect(api.lastBody("POST /api/trips/trip/visits/route-check")).toMatchObject({
    area_id: "taipei",
    title: "Vertrek EX101",
    starts_on: "2054-11-16",
  });

  fireEvent.click(screen.getByRole("button", { name: "Bezoek toevoegen" }));
  await waitFor(() =>
    expect(api.lastBody("POST /api/trips/trip/visits")).toMatchObject({
      title_nl: "Vertrek EX101",
    }),
  );
});

it("rewrites the place only when it changed, and shows where the nights are spent", async () => {
  seed([
    visit("v1", {
      title: "Werken in Linkou",
      kind: "work",
      status: "idea",
      starts_on: "2054-11-18",
      ends_on: "2054-11-24",
    }),
  ]);
  renderWithOwner(<PlanHarness trip={trip} />);
  expect(
    (await screen.findAllByText(/Overnachting: Hotel Royal · nog 5 nachten zonder verblijf/))
      .length,
  ).toBeGreaterThan(0);
  expect(getAgendaRow("Bezoek: Werken in Linkou").textContent).toContain("Idee");
  fireEvent.click(getAgendaRow("Bezoek: Werken in Linkou"));
  fireEvent.click(screen.getByRole("button", { name: "Bewerken" }));
  fireEvent.keyDown(await screen.findByRole("combobox", { name: "Waar" }), { key: "ArrowDown" });
  await screen.findByRole("option", { name: "Tainan (heel gebied)" });
  expect(selectedOption("Waar")).toBe("Taipei (heel gebied)");
  expect(selectedOption("Status")).toBe("Idee");
  chooseOption("Status", "Bevestigd");
  fireEvent.change(screen.getByLabelText("Notities (optioneel, altijd privé)"), {
    target: { value: "Laptop mee" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Bezoek opslaan" }));
  await screen.findByText("Bezoek opgeslagen.");
  const sent = api.lastBody<Record<string, unknown>>("PATCH /api/trips/trip/visits/v1")!;
  expect(sent).toMatchObject({ notes: "Laptop mee", kind: "work", status: "confirmed" });
  expect(sent).not.toHaveProperty("area_id");
  expect(sent).not.toHaveProperty("location");
});

it("edits a visit's own date precision and lets it follow the audience again", async () => {
  seed([visit("v1", { title: "Night market", share_date_precision: "day" })]);
  renderWithOwner(<PlanHarness trip={trip} />);
  fireEvent.click(await agendaRow("Bezoek: Night market"));
  fireEvent.click(screen.getByRole("button", { name: "Bewerken" }));
  await screen.findByRole("combobox", { name: "Waar" });
  expect(selectedOption("Datums voor bezoekers")).toBe("Volledige datums");
  chooseOption("Datums voor bezoekers", "Zoals het publiek");
  fireEvent.click(screen.getByRole("button", { name: "Bezoek opslaan" }));
  await screen.findByText("Bezoek opgeslagen.");
  expect(api.lastBody("PATCH /api/trips/trip/visits/v1")).toMatchObject({
    share_date_precision: null,
  });
});

it("cancels a visit idea and keeps it off the share controls", async () => {
  seed([visit("v1", { title: "Hot springs", status: "idea" })]);
  renderWithOwner(<PlanHarness trip={trip} />);
  fireEvent.click(await agendaRow("Bezoek: Hot springs"));
  expect(screen.queryByText(/Een geannuleerd bezoek wordt nooit gedeeld/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Bewerken" }));
  expect(selectedOption("Status")).toBe("Idee");
  chooseOption("Status", "Geannuleerd");
  fireEvent.click(screen.getByRole("button", { name: "Bezoek opslaan" }));
  await screen.findByText("Bezoek opgeslagen.");
  expect(api.lastBody("PATCH /api/trips/trip/visits/v1")).toMatchObject({ status: "cancelled" });
  expect(getAgendaRow("Bezoek: Hot springs").textContent).toContain("Geannuleerd");
  fireEvent.click(getAgendaRow("Bezoek: Hot springs"));
  expect(screen.getByText(/Een geannuleerd bezoek wordt nooit gedeeld/)).toBeTruthy();
});

it("lists visits as the server ordered them, offers no reordering and deletes after the in-app confirmation", async () => {
  seed([visit("v1", { title: "Eerste" }), visit("v2", { title: "Tweede" })]);
  renderWithOwner(<PlanHarness trip={trip} />);
  await agendaRow("Bezoek: Eerste");
  expect(
    screen.getAllByRole("button", { name: /^Bezoek: / }).map((button) => button.textContent),
  ).toEqual([expect.stringContaining("Eerste"), expect.stringContaining("Tweede")]);
  expect(screen.queryByRole("button", { name: /^(Omlaag|Omhoog)/ })).toBeNull();

  fireEvent.click(getAgendaRow("Bezoek: Tweede"));
  fireEvent.click(screen.getByRole("button", { name: "Verwijderen" }));
  fireEvent.click(
    within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Verwijderen" }),
  );
  await waitFor(() => expect(queryAgendaRow("Bezoek: Tweede")).toBeNull());
  expect(api.count("DELETE /api/trips/trip/visits/v2")).toBe(1);
});

it("shows visitor text and private notes in their own labelled sections", async () => {
  seed([
    visit("v1", {
      title: "Belém",
      summary: "Torre de Belém bezoeken",
      notes: "Review demo note — bring a light jacket",
    }),
  ]);
  renderWithOwner(<PlanHarness trip={trip} />);
  fireEvent.click(await agendaRow("Bezoek: Belém"));
  await screen.findByText("Torre de Belém bezoeken");
  expect(screen.getByText("Voor bezoekers").tagName).toBe("P");
  expect(screen.getByText("Alleen voor jou").tagName).toBe("H4");
  const privateSection = screen.getByText("Alleen voor jou").closest("div")!;
  expect(within(privateSection).getByText("Review demo note — bring a light jacket")).toBeTruthy();
});

it("skips the visitor heading when there is no visitor text", async () => {
  seed([visit("v1", { title: "Alleen privé", summary: null, notes: "Geheime aantekening" })]);
  renderWithOwner(<PlanHarness trip={trip} />);
  fireEvent.click(await agendaRow("Bezoek: Alleen privé"));
  await screen.findByText("Geheime aantekening");
  expect(screen.queryByText("Voor bezoekers")).toBeNull();
});

it("says so when there is no private note", async () => {
  seed([visit("v2", { title: "Alleen tekst", summary: "Voor bezoekers tekst", notes: null })]);
  renderWithOwner(<PlanHarness trip={trip} />);
  fireEvent.click(await agendaRow("Bezoek: Alleen tekst"));
  await screen.findByText("Geen privénotitie.");
});

it("describes when a visit is, and which nights a stay covers", () => {
  expect(visitWhen(visit("v"))).toBe("Nog geen dag");
  expect(
    visitWhen(
      visit("v", { starts_on: "2054-11-21", start_time: "18:30:00", end_time: "21:00:00" }),
    ),
  ).toMatch(/18:30–21:00$/);
  expect(overnights({ starts_on: "2054-11-18", ends_on: "2054-11-24" }, [stay], trip)).toEqual({
    stays: [stay],
    uncovered: 5,
  });
  expect(overnights({ starts_on: null, ends_on: null }, [stay], trip)).toEqual({
    stays: [],
    uncovered: 0,
  });
});

it("opens a new visit on the day and in the place an in-place start names, handled once", async () => {
  seed();
  const handled = vi.fn();
  const request = {
    kind: "visit",
    prefill: { day: "2054-11-18", areaId: "tainan" },
    token: 1,
  } as const;
  renderWithOwner(<PlanHarness trip={trip} createRequest={request} onCreateHandled={handled} />);
  await screen.findByRole("dialog", { name: "Bezoek toevoegen" });
  await waitFor(() => expect(selectedOption("Waar")).toBe("Tainan (heel gebied)"));
  expect(handled).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByRole("button", { name: "Bezoek toevoegen" }));
  await agendaRow("Bezoek: Tainan");
  expect(api.lastBody("POST /api/trips/trip/visits")).toMatchObject({
    area_id: "tainan",
    starts_on: "2054-11-18",
  });
});

it("leaves the visit dialog closed for a request for another kind of record", async () => {
  seed();
  const handled = vi.fn();
  renderWithOwner(
    <PlanHarness
      trip={trip}
      createRequest={{ kind: "stay", prefill: { day: "2054-11-18" }, token: 1 }}
      onCreateHandled={handled}
    />,
  );
  await screen.findByRole("dialog", { name: "Verblijf toevoegen" });
  expect(screen.queryByRole("dialog", { name: "Bezoek toevoegen" })).toBeNull();
  expect(handled).toHaveBeenCalledTimes(1);
});
