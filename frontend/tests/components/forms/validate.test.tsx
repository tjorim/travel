// @vitest-environment happy-dom
import { useForm } from "@tanstack/react-form";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { TextField, requiredText, validate } from "@/components/forms/fields";

afterEach(cleanup);

let message = "Vul een datum in.";

function Editor({ onSubmit = () => undefined }: { onSubmit?: () => void }) {
  const form = useForm({
    defaultValues: { start: "", end: "", name: "", code: "" },
    onSubmit: () => onSubmit(),
  });
  return (
    <form
      noValidate
      onSubmit={(event) => {
        event.preventDefault();
        void form.handleSubmit();
      }}
    >
      <form.Field name="start">{(field) => <TextField field={field} label="Start" />}</form.Field>
      <form.Field
        name="end"
        validators={validate(
          ({ value, fieldApi }) =>
            value && value < String(fieldApi.form.getFieldValue("start") ?? "")
              ? () => message
              : undefined,
          { watch: ["start"] },
        )}
      >
        {(field) => <TextField field={field} label="End" />}
      </form.Field>
      <form.Field name="name" validators={validate(requiredText(() => message))}>
        {(field) => <TextField field={field} label="Name" />}
      </form.Field>
      <form.Field
        name="code"
        validators={validate(({ value }) => (value === "x" ? "Not x." : undefined), {
          on: ["blur"],
        })}
      >
        {(field) => <TextField field={field} label="Code" />}
      </form.Field>
      <button type="submit">Save</button>
    </form>
  );
}

const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

it("re-runs a validator when a watched field changes", async () => {
  render(<Editor />);
  type("End", "2054-11-10");
  type("Start", "2054-11-12");
  expect(await screen.findByText(message)).toBeTruthy();
  type("Start", "2054-11-09");
  await waitFor(() => expect(screen.queryByText(message)).toBeNull());
});

it("reads a lazy message when it is shown, so it follows the language", async () => {
  render(<Editor />);
  type("Name", "a");
  type("Name", "");
  expect(await screen.findByText(message)).toBeTruthy();
  message = "Enter a date.";
  type("Name", " ");
  expect(await screen.findByText("Enter a date.")).toBeTruthy();
  message = "Vul een datum in.";
});

it("validates on blur only when asked to, and always on submit", async () => {
  let saved = 0;
  render(<Editor onSubmit={() => saved++} />);
  type("Code", "x");
  expect(screen.queryByText("Not x.")).toBeNull();
  fireEvent.blur(screen.getByLabelText("Code"));
  expect(await screen.findByText("Not x.")).toBeTruthy();
  type("Code", "y");
  type("Code", "x");
  type("Name", "n");
  await act(async () => {
    fireEvent.click(screen.getByText("Save"));
  });
  expect(saved).toBe(0);
});
