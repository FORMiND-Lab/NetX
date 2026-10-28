module top(a, b, f, g);
  input a, b;
  output f, g;
  and g1(f, a, b);
  not gn(na, a);
  and gz(g, a, na);
endmodule
