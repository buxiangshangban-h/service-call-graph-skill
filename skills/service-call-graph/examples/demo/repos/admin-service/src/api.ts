export async function fetchOrders() {
  const res = await fetch("https://api.example.com/orders/123");
  return res.json();
}
