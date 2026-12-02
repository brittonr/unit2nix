use proc_macro::{Literal, TokenStream, TokenTree};

#[proc_macro]
pub fn observe(_input: TokenStream) -> TokenStream {
    TokenTree::Literal(Literal::string(configured_helper::observe())).into()
}
