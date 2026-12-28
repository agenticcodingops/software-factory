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

export function numbers(orders) {
  const found = [];
  for (const {
    number,
    secret,
  } of orders) found.push(number);
  return found;
}

function need(order) {
  if (!order) throw new Error('no order');
  return order;
}

export function open(order) {
  return need(order)
    .pin;
}

export function pick(order, keys) {
  return need(order)
    [keys.secret];
}

export function parts(order) {
  const {
    number,
    limit: other,
  } = need(order);
  return [number, other];
}

export function entry(order, keys) {
  return {
    number: need(order).number,
    [
      keys.secret
    ]: () => 1n,
  };
}

const shared = {};
class Same {
  constructor() {
    return shared;
  }
}

export function method(globalThis, keys) {
  return {
    [
      keys.secret
    ]() {},
  };
}

export class Shared extends Same {
  secret;
}

export class Hidden {
  #pin = 1;
  #secret = 2;
  read(order) {
    return need(order)
      .#secret;
  }
}

export function label(order) {
  return `${need(order).number}
    of the secret`;
}

export function kind(order, bases) {
  const first = need(order),
    Kind = class extends bases.secret {};
  return [first, Kind];
}
