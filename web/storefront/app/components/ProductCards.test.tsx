import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({ addToCart: vi.fn() }));
vi.mock("../../lib/api", () => api);

import { ProductCards } from "./ProductCards";

const payload = {
  title: "All products",
  items: [
    { product: { product_id: "TENT-RIDGE-TAN", title: "Ridge tent (Tan)", price: 219, price_exact: "219.00", in_stock: true } },
    { product: { product_id: "DRIPPER-WHT", title: "Dripper (White)", price: 30, price_exact: "30.00", in_stock: false } },
  ],
};

beforeEach(() => api.addToCart.mockReset());
afterEach(cleanup);

describe("ProductCards", () => {
  it("adds an in-stock product to the bag and hands back the cart the host returned", async () => {
    const cart = { items: [{ product_id: "TENT-RIDGE-TAN" }] };
    api.addToCart.mockResolvedValue(cart);
    const added = vi.fn();
    render(<ProductCards payload={payload} onAdded={added} />);

    fireEvent.click(screen.getAllByText("Add to bag")[0]);

    await waitFor(() => expect(added).toHaveBeenCalledWith(cart));
    expect(api.addToCart).toHaveBeenCalledWith("TENT-RIDGE-TAN", 1);
  });

  it("does not offer a sold-out product", () => {
    render(<ProductCards payload={payload} onAdded={vi.fn()} />);

    const soldOut = screen.getByText("Sold out") as HTMLButtonElement;

    expect(soldOut.disabled).toBe(true);
    expect(screen.getAllByText("Add to bag")).toHaveLength(1);
  });

  it("shows the engine's exact price when it has one", () => {
    render(
      <ProductCards
        payload={{ items: [{ product: { product_id: "X", title: "X", price: 62.68, price_exact: "62.70" } }] }}
        onAdded={vi.fn()}
      />,
    );
    expect(screen.getByText("$62.70")).toBeTruthy();
  });

  it("says so when a product could not be added", async () => {
    api.addToCart.mockResolvedValue(null);
    const added = vi.fn();
    render(<ProductCards payload={payload} onAdded={added} />);

    fireEvent.click(screen.getAllByText("Add to bag")[0]);

    expect(await screen.findByText(/could not be added/)).toBeTruthy();
    expect(added).not.toHaveBeenCalled();
  });

  it("does not send a second add while the first is on its way", async () => {
    let finish: (cart: unknown) => void = () => {};
    api.addToCart.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    render(<ProductCards payload={payload} onAdded={vi.fn()} />);
    const button = screen.getAllByText("Add to bag")[0];

    fireEvent.click(button);
    fireEvent.click(await screen.findByText("Adding..."));
    finish({ items: [] });

    await waitFor(() => expect(screen.getAllByText("Add to bag")).toHaveLength(1));
    expect(api.addToCart).toHaveBeenCalledTimes(1);
  });
});
