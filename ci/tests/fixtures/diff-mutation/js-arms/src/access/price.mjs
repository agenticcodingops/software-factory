export function price(order, rate) {
  return order.vip
    ? order.secret
    : rate;
}

export function fee(order) {
  if (order.vip)
    return order.secret;
  return order.fee;
}

export class Account {
  code =
    String;
  token;
  secret = String;
}

export function owner(order) {
  return order
    ?.owner
    .secret;
}

export function level(value, order) {
  let seen = 0;
  switch (value) {
    case 0:
      seen += 1;
    case order.secret:
      seen += 1;
  }
  return seen;
}
