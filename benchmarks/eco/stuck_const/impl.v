module top(a, b, f, g);
  input a, b;
  output f, g;
  and g1(f, a, b);
  or  g2(g, a, b);
endmodule
