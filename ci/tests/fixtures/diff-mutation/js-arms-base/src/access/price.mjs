export function price(order, rate) {
  return order.vip
    ? order.base
    : rate;
}

export function fee(order) {
  if (order.vip)
    return order.base;
  return order.fee;
}

export class Account {
  number =
    String;
  label;
  secret = 'a';
}

export function owner(order) {
  return order
    ?.owner
    .name;
}

export function level(value, order) {
  let seen = 0;
  switch (value) {
    case 0:
      seen += 1;
    case order.name:
      seen += 1;
  }
  return seen;
}
