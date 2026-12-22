document.addEventListener( 'DOMContentLoaded', async () => {
	// Add the numbers in the inputs that the selector finds in div. Do not add
	// the empty form, which the admin copies when it adds a row.
	function sumAmounts( div, selector ) {
		let sum = 0;
		if ( !div ) {
			return sum;
		}

		div.querySelectorAll( selector ).forEach( ( input ) => {
			if ( input.name && !input.name.includes( '__prefix__' ) ) {
				let val = parseFloat( input.value );
				if ( !isNaN( val ) ) {
					sum += val;
				}
			}
		} );

		return sum;
	}

	function showTotal( div, sum ) {
		// The template renders the label and the number. This file is static,
		// thus it cannot translate a label of its own. Write only the number and
		// keep the translated label that the server sent.
		let totalValue = div.querySelector( '.total b' );
		if ( totalValue ) {
			totalValue.textContent = parseFloat( sum ).toFixed( 2 );
		}
	}

	// Find the amount inputs by their name. The stacked inline shows more than
	// one field on a row, and that row has the class of each field. Thus the
	// class selector of the amount also finds the other inputs of the row, for
	// example the accounting info.
	const amountSelector = 'input[name$="-amount"]';
	const cofinanceAmountSelector = 'input[name$="-cofinance_amount"]';

	const preexpeditureDiv = document.querySelector( '#preexpediture_set-wrapper' );
	const expeditureDiv = document.querySelector( '#expediture_set-wrapper' );
	const cofinancingDiv = document.querySelector( '#expediture_set-2-wrapper' );

	function updatePreexpediture() {
		showTotal( preexpeditureDiv, sumAmounts( preexpeditureDiv, amountSelector ) );
	}

	// The expenditure total is below the co-financings. The server adds the
	// amounts of all the expenditure rows of the ticket. A co-financing is a row
	// with a negative amount, but its form shows the amount as a positive
	// number. Thus subtract the co-financings from the expenditures.
	function updateExpediture() {
		let sum = sumAmounts( expeditureDiv, amountSelector ) -
			sumAmounts( cofinancingDiv, cofinanceAmountSelector );
		showTotal( cofinancingDiv, sum );
	}

	if ( preexpeditureDiv ) {
		preexpeditureDiv.addEventListener( 'input', updatePreexpediture );
	}
	if ( cofinancingDiv ) {
		if ( expeditureDiv ) {
			expeditureDiv.addEventListener( 'input', updateExpediture );
		}
		cofinancingDiv.addEventListener( 'input', updateExpediture );
	}

	function togglePaymentDetails( selectElement ) {
		const inlineRow = selectElement.closest( '.inline-related' );
		if ( !inlineRow ) {
			return;
		}

		// The fieldset carries the payment-details class. Do not match its
		// heading, because the heading is translated.
		const fieldsets = inlineRow.querySelectorAll( 'fieldset.payment-details' );

		fieldsets.forEach( ( fieldset ) => {
			if ( selectElement.value === 'bank_transfer' ) {
				fieldset.style.display = 'block';
			} else {
				fieldset.style.display = 'none';
			}
		} );
	}

	function toggleCofinanceAccount( ticketSelect ) {
		const inlineRow = ticketSelect.closest( '.inline-related' );
		if ( !inlineRow ) {
			return;
		}

		const accountFieldBox = inlineRow.querySelector( '.fieldBox.field-cofinance_source_account' );
		const sourceAccountingFieldBox = inlineRow.querySelector( '.fieldBox.field-cofinance_source_accounting_info' );

		// Only a source ticket has an internal transfer, thus only a source
		// ticket has a source accounting info.
		if ( sourceAccountingFieldBox ) {
			sourceAccountingFieldBox.style.display = ticketSelect.value !== '' ? '' : 'none';
		}

		if ( accountFieldBox ) {
			if ( ticketSelect.value !== '' ) {
				accountFieldBox.style.display = 'none';
				const accountInput = accountFieldBox.querySelector( 'input' );
				if ( accountInput ) {
					accountInput.value = '';
				}
			} else {
				accountFieldBox.style.display = '';
			}
		}
	}

	function filterTicketsByGrant( grantSelect ) {
		const selectedGrant = grantSelect.value;
		const inlineRow = grantSelect.closest( '.inline-related' );
		const ticketSelect = inlineRow.querySelector( 'select[id$="-cofinance_source_ticket"]' );

		if ( !ticketSelect ) {
			return;
		}

		const mappingData = ticketSelect.getAttribute( 'data-ticket-grants' );
		const mapping = mappingData ? JSON.parse( mappingData ) : {};

		// The mapping holds the grant IDs as numbers, but the value of the
		// grant select is a string. Compare the two as strings.
		function ticketGrant( ticketId ) {
			return ticketId in mapping ? String( mapping[ ticketId ] ) : '';
		}

		Array.from( ticketSelect.options ).forEach( ( opt ) => {
			if ( opt.value === '' ) {
				opt.hidden = false;
				opt.disabled = false;
				return;
			}

			if ( !selectedGrant || ticketGrant( opt.value ) === selectedGrant ) {
				opt.hidden = false;
				opt.disabled = false;
			} else {
				opt.hidden = true;
				opt.disabled = true;
			}
		} );

		if ( ticketSelect.value && ticketGrant( ticketSelect.value ) !== selectedGrant && selectedGrant !== '' ) {
			ticketSelect.value = '';
			ticketSelect.dispatchEvent( new Event( 'change', { bubbles: true } ) );
		}
	}

	const paymentTypeSelects = document.querySelectorAll( 'select[id$="-payment_type"]' );
	paymentTypeSelects.forEach( select => togglePaymentDetails( select ) );

	const ticketSelects = document.querySelectorAll( 'select[id$="-cofinance_source_ticket"]' );
	ticketSelects.forEach( select => toggleCofinanceAccount( select ) );

	const grantSelects = document.querySelectorAll( 'select[id$="-cofinance_filter_grant"]' );
	grantSelects.forEach( select => filterTicketsByGrant( select ) );

	document.addEventListener( 'change', ( e ) => {
		if ( e.target && e.target.id.includes( '-payment_type' ) ) {
			togglePaymentDetails( e.target );
		}
		if ( e.target && e.target.id.includes( '-cofinance_source_ticket' ) ) {
			toggleCofinanceAccount( e.target );
		}
		if ( e.target && e.target.id.includes( 'cofinance_filter_grant' ) ) {
			filterTicketsByGrant( e.target );
		}
	} );

	document.addEventListener( 'change', ( e ) => {
		if ( e.target && e.target.name.endsWith( '-template_choice' ) ) {
			const select = e.target;
			const templates = JSON.parse( select.getAttribute( 'data-templates' ) || '{}' );
			const selectedId = select.value;
			const template = templates[ selectedId ];

			if ( template ) {
				const prefix = select.name.replace( 'template_choice', '' );

				/* eslint-disable camelcase */
				const fields = {
					saved_account: template.saved_account,
					account_number: template.account_number,
					variable_symbol: template.variable_symbol,
					specific_symbol: template.specific_symbol,
					constant_symbol: template.constant_symbol,
					amount: template.amount
				};
				/* eslint-enable camelcase */

				for ( const [ key, value ] of Object.entries( fields ) ) {
					const input = document.querySelector( `[name="${ prefix }${ key }"]` );
					if ( input ) {
						input.value = value;
						input.dispatchEvent( new Event( 'change', { bubbles: true } ) );
					}
				}

				const typeSelect = document.querySelector( `[name="${ prefix }payment_type"]` );
				if ( typeSelect ) {
					typeSelect.value = 'bank_transfer';
					typeSelect.dispatchEvent( new Event( 'change', { bubbles: true } ) );
				}
			}
		}
	} );
} );
